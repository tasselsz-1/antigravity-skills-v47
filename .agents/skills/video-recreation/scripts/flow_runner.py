#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V4.7 Google Flow 分断防限流推流执行器 (flow_runner.py)
子命令：doctor | plan | sync-index | register-project | setup-characters | rebind-plan | run | upscale | status | reset-breaker
设计原则：
- 全程原子落盘（flow_run_plan.json / flow_run_state.json / flow_project_index.json / flow_run_log.jsonl / flow_progress.md）
- 默认每波 3 段、单次执行仅跑 1 波即收口，给出下一波续跑命令
- 零并发（单飞锁）+ 滚动流量上限 + 实时积分底线探测 + 零自动重试（防重复扣点与封控）
- 多 Project 50 段轮换台账 + 按 Project 隔离纯英文中性代号人物卡 + 工作区确定性脱敏缓存 neutral_refs_cache/
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ipaddress
import json
import os
import queue
import random
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from flow_plan_builder import (
    R2V_MAX_REFS,
    build_flow_plan,
    normalize_seg_id,
    render_progress_markdown,
    resolve_asset_path,
    resolve_episode_paths,
)
from flow_project_index import (
    DEFAULT_ROTATE_EVERY_SEGMENTS,
    ensure_project_entry,
    get_project_characters,
    is_valid_neutral_character_name,
    load_project_index,
    record_project_character,
    record_segment_project,
    record_upload_entries,
    resolve_neutral_character_name,
    resolve_segment_project_id,
    save_project_index,
    sha256_file_hex,
    stage_neutral_ref_file,
    summarize_project_index,
    sync_index_from_state,
)
from flow_traffic_guard import (
    AccountIsolationError,
    business_json,
    decode_gflow_failure,
    flow_subprocess_env,
    gflow_subprocess_args,
    is_waf_failure,
    needs_reconciliation,
    resolve_account_binding,
    resolve_global_dispatch_lock_path,
    resolve_profile_db_path,
    resolve_profile_ledger_path,
    resolve_profile_lock_path,
    inspect_global_dispatch_lock,
    verified_upscale_path,
    validate_upscale_local_file,
    run_doctor_checks,
    DEFAULT_LEDGER_PATH,
    DEFAULT_GLOBAL_LOCK_PATH,
    DEFAULT_VIDEO_MAX_PER_DAY,
    DEFAULT_VIDEO_MAX_PER_HOUR,
    EXIT_AUTH_OR_CAPTCHA,
    EXIT_CONTENT_POLICY,
    EXIT_CREDIT_GUARD,
    EXIT_HARD_BLOCK,
    EXIT_OK,
    EXIT_TRAFFIC_CAP,
    EXIT_UNCERTAIN_IN_FLIGHT,
    EXIT_VALIDATION_ERROR,
    DAEMON_IDLE_TIMEOUT, DAEMON_PAGE_MAX_AGE, DAEMON_PAGE_MAX_MINTS,
    classify_video_media_inputs,
    count_local_upload_refs,
    count_verified_uuid_fallback_uploads,
    is_media_uuid,
    supported_gflow_version,
    GlobalDispatchLock,
    SingleFlightLock,
    flow_state_locks,
    TrafficGovernor,
    TrafficPolicy,
    append_jsonl,
    atomic_write_json,
    atomic_write_text,
    canonical_json_digest,
    classify_gflow_failure,
    compute_file_sha256,
    is_local_pre_submit_failure,
    is_upload_rate_limit,
    iso_now,
    load_json_safe,
    parse_retry_after_sec,
    resolve_default_gflow_profile_offline,
)

MCP_CONFIG_PATH = Path.home() / ".gemini" / "config" / "mcp_config.json"


def find_gflow_bin(override: str = "") -> str:
    if override and Path(override).is_file():
        return str(Path(override).resolve())
    found = shutil.which("gflow")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "gflow.exe"
    if fallback.is_file():
        return str(fallback)
    return ""


def _is_real_gflow_binary(gflow_bin: str) -> bool:
    """判定 gflow_bin 是否为真实可执行的 gflow 二进制（排除空值、mock 及脚本包装器）。"""
    if not gflow_bin:
        return False
    p = Path(gflow_bin)
    if p.name.lower() in {"gflow", "gflow.exe"}:
        return True
    if not p.is_file():
        return False
    if "mock" in p.name.lower():
        return False
    if p.suffix.lower() in {".cmd", ".bat", ".sh", ".py", ".ps1"}:
        return False
    return True


def _resolve_gflow_venv_python(gflow_bin: str, explicit_python: str = "") -> str | None:
    """解析 gflow-cli 所属 uv/venv Python 可执行文件路径。"""
    candidates: list[Path] = []
    if explicit_python and str(explicit_python).strip():
        candidates.append(Path(str(explicit_python).strip()))
    env_py = os.environ.get("GFLOW_CLI_PYTHON", "").strip()
    if env_py:
        candidates.append(Path(env_py))
    if gflow_bin:
        parent = Path(gflow_bin).resolve().parent
        candidates.extend([parent / "python.exe", parent / "python", parent / "python3"])
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(Path(appdata) / "uv" / "tools" / "gflow-cli" / "Scripts" / "python.exe")
    else:
        candidates.append(Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "gflow-cli" / "Scripts" / "python.exe")
    candidates.extend([
        Path.home() / ".local" / "share" / "uv" / "tools" / "gflow-cli" / "bin" / "python",
        Path.home() / ".local" / "share" / "uv" / "tools" / "gflow-cli" / "bin" / "python3",
    ])
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    return None


def default_daemon_state_path(profile: str = "") -> Path:
    """返回指定（或当前有效默认）profile 的跨波常驻视频热会话状态文件路径。"""
    eff_profile = str(profile or "").strip() or _current_default_profile()
    safe_profile = re.sub(r"[^A-Za-z0-9._-]+", "_", eff_profile or "default")
    return Path.home() / ".gemini" / f"gflow_video_daemon_{safe_profile}.json"


def default_daemon_log_path(profile: str = "") -> Path:
    """返回指定（或当前有效默认）profile 的跨波常驻视频热会话日志文件路径。"""
    eff_profile = str(profile or "").strip() or _current_default_profile()
    safe_profile = re.sub(r"[^A-Za-z0-9._-]+", "_", eff_profile or "default")
    return Path.home() / ".gemini" / f"gflow_video_daemon_{safe_profile}.log"


def _resolve_daemon_state_path(
    profile: str = "",
    daemon_state_file: str | Path = "",
    *,
    governor: TrafficGovernor | None = None,
) -> Path:
    raw = str(daemon_state_file or "").strip()
    if raw:
        return Path(raw).expanduser()
    eff_profile = str(profile or "").strip() or _current_default_profile()
    if governor is not None and governor.ledger_path != DEFAULT_LEDGER_PATH:
        safe_profile = re.sub(r"[^A-Za-z0-9._-]+", "_", eff_profile or "default")
        return governor.ledger_path.with_name(f"{governor.ledger_path.stem}_daemon_{safe_profile}.json")
    return default_daemon_state_path(eff_profile)


def _resolve_daemon_log_path(profile: str = "", state_path: Path | None = None) -> Path:
    eff_profile = str(profile or "").strip() or _current_default_profile()
    def_state = default_daemon_state_path(eff_profile)
    if state_path is not None and state_path != def_state:
        return state_path.with_suffix(".log")
    return default_daemon_log_path(eff_profile)


def _normalize_loopback_host(host: str) -> str | None:
    """将环回主机规范化为字面环回 IP（'localhost' -> '127.0.0.1'，支持 '[::1]'），非环回一律返回 None。"""
    raw = str(host or "").strip()
    if not raw:
        return None
    if raw.lower() == "localhost":
        return "127.0.0.1"
    candidate = raw[1:-1].strip() if (raw.startswith("[") and raw.endswith("]")) else raw
    if not candidate or "%" in candidate:
        return None
    try:
        ip_obj = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    return ip_obj.compressed if ip_obj.is_loopback else None


def _is_loopback_host(host: str) -> bool:
    """仅允许本机环回地址，防止陈旧或被篡改 state 指向非本机端点。"""
    return _normalize_loopback_host(host) is not None


def _get_handle_create_ts(handle: int) -> float | None:
    """从已打开的 Windows 进程内核句柄读取启动时间戳，避免按裸 PID 重复打开。"""
    if not handle or os.name != "nt":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        ct = ctypes.c_uint64()
        et = ctypes.c_uint64()
        kt = ctypes.c_uint64()
        ut = ctypes.c_uint64()
        if kernel32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return (ct.value / 10_000_000.0) - 11644473600.0
    except Exception:
        return None
    return None


def _get_process_create_ts(pid: int) -> float | None:
    """获取目标进程启动的 Unix 时间戳（Windows 通过 GetProcessTimes，失败返回 None）。"""
    if not isinstance(pid, int) or pid <= 0 or os.name != "nt":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            return _get_handle_create_ts(handle)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _get_process_cmdline(pid: int) -> str | None:
    """读取目标 PID 的命令行字符串（无法确认时返回 None，绝不猜测）。"""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        try:
            res = subprocess.run(
                [
                    "powershell", "-NoProfile", "-NonInteractive", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0:
                out = (res.stdout or "").strip()
                return out if out else None
        except (OSError, subprocess.TimeoutExpired):
            return None
        return None
    proc_cmd = Path(f"/proc/{int(pid)}/cmdline")
    if proc_cmd.is_file():
        try:
            raw = proc_cmd.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            return raw if raw else None
        except OSError:
            return None
    try:
        res = subprocess.run(["ps", "-p", str(int(pid)), "-o", "args="], capture_output=True, text=True, timeout=5, check=False)
        if res.returncode == 0:
            out = (res.stdout or "").strip()
            return out if out else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def _verify_daemon_process_identity(pid: int, state: dict[str, Any], state_path: Path) -> bool | None:
    """
    在 RPC 不可达需兜底强停前校验 PID 是否确属目标 flow_video_worker daemon。
    - True: 确认为本 state 对应的 daemon 进程，允许强停；
    - False: 明确不是目标 daemon（如陈旧 state 遇 PID 复用），严禁强杀；
    - None: 无法读取进程身份，按保守策略拒绝强杀。
    """
    if not isinstance(pid, int) or pid <= 0 or not _is_pid_alive(pid):
        return False
    started_at = float(state.get("started_at") or 0.0) if isinstance(state, dict) else 0.0
    create_ts = _get_process_create_ts(pid)
    if started_at > 0.0 and create_ts is not None:
        if (create_ts - started_at) > 120.0 or (started_at - create_ts) > 300.0:
            return False
    cmdline = _get_process_cmdline(pid)
    if cmdline is None:
        return None
    norm_cmd = cmdline.replace("\\", "/").lower()
    if "flow_video_worker.py" not in norm_cmd or "--serve-tcp" not in norm_cmd:
        return False
    launch_id = str(state.get("chrome_launch_id") or "").strip().lower() if isinstance(state, dict) else ""
    if launch_id and launch_id not in norm_cmd:
        return False
    state_name = state_path.name.lower()
    state_full = str(state_path.resolve()).replace("\\", "/").lower()
    if state_full not in norm_cmd and state_name not in norm_cmd and not launch_id:
        return False
    return True


def _terminate_popen_safely(proc: Any, *, timeout_sec: float = 6.0) -> bool:
    """仅通过已持有的子进程句柄终止并等待退出，绝不按裸 PID 触发 taskkill/os.kill。"""
    if proc is None:
        return True
    try:
        if proc.poll() is not None:
            return True
    except Exception:
        return False
    term_wait = max(0.5, min(3.0, float(timeout_sec) * 0.5))
    kill_wait = max(0.5, float(timeout_sec) - term_wait)
    with contextlib.suppress(Exception):
        proc.terminate()
    with contextlib.suppress(Exception):
        proc.wait(timeout=term_wait)
    try:
        if proc.poll() is not None:
            return True
    except Exception:
        return False
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=kill_wait)
    try:
        return proc.poll() is not None
    except Exception:
        return False


def _state_matches_daemon_instance(
    state: Any,
    *,
    expected_pid: int = 0,
    expected_token: str = "",
    expected_launch_id: str = "",
) -> bool:
    """判断磁盘上的 state 快照是否仍归属于目标 daemon 实例（防止误删新启动实例的 state）。"""
    if not isinstance(state, dict):
        return False
    st_pid = int(state.get("pid") or 0)
    if expected_pid > 0 and st_pid != expected_pid:
        return False
    st_token = str(state.get("token") or "").strip()
    if expected_token and st_token != expected_token:
        return False
    st_launch = str(state.get("chrome_launch_id") or "").strip()
    if expected_launch_id and st_launch != expected_launch_id:
        return False
    return bool(expected_pid > 0 or expected_token or expected_launch_id)


def _unlink_state_if_matches(
    state_path: Path,
    *,
    expected_pid: int = 0,
    expected_token: str = "",
    expected_launch_id: str = "",
) -> bool:
    """仅当磁盘 state 仍归属同一 daemon 实例时清理，避免删除已替换的新实例 state。"""
    if not state_path.is_file():
        return False
    cur_state = load_json_safe(state_path, default=None)
    if not _state_matches_daemon_instance(
        cur_state,
        expected_pid=expected_pid,
        expected_token=expected_token,
        expected_launch_id=expected_launch_id,
    ):
        return False
    with contextlib.suppress(OSError):
        state_path.unlink(missing_ok=True)
        return True
    return False


def _verify_and_terminate_daemon_pid(
    pid: int,
    state: dict[str, Any],
    state_path: Path,
    *,
    timeout_sec: float = 8.0,
) -> tuple[bool | None, bool, str]:
    """
    附着既有 daemon（未持有 Popen 句柄）时的原子级身份核验与句柄终止。
    Windows 上先打开内核句柄锁定该进程实例（防止 PID 复用），持句柄核验身份后直接 TerminateProcess(handle)。
    返回 (identity_verified, stopped, detail)。
    """
    if not isinstance(pid, int) or pid <= 0:
        return None, True, ""
    if os.name == "nt":
        PROCESS_TERMINATE = 0x0001
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        STILL_ACTIVE = 259
        WAIT_OBJECT_0 = 0
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
            False,
            int(pid),
        )
        if not handle:
            err = int(kernel32.GetLastError())
            if err == 87 and not _is_pid_alive(pid):
                return True, True, ""
            return None, False, f"无法打开 PID {pid} 受控进程句柄 (WinError {err})，已拒绝裸 PID 强杀"
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and int(exit_code.value) != STILL_ACTIVE:
                return True, True, ""
            # 持有内核句柄期间 PID 不会被内核复用给新进程，此时核验目标实例身份
            identity = _verify_daemon_process_identity(pid, state, state_path)
            if identity is not True:
                return identity, False, ""
            started_at = float(state.get("started_at") or 0.0) if isinstance(state, dict) else 0.0
            h_create_ts = _get_handle_create_ts(handle)
            if started_at > 0.0 and h_create_ts is not None:
                if (h_create_ts - started_at) > 120.0 or (started_at - h_create_ts) > 300.0:
                    return False, False, f"句柄创建时间与 state.started_at 不一致 (PID {pid})"
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and int(exit_code.value) != STILL_ACTIVE:
                return True, True, ""
            ok_term = bool(kernel32.TerminateProcess(handle, 1))
            if not ok_term:
                err_t = int(kernel32.GetLastError())
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and int(exit_code.value) != STILL_ACTIVE:
                    return True, True, ""
                return True, False, f"TerminateProcess 句柄终止失败 (PID {pid}, WinError {err_t})"
            wait_ms = max(500, int(max(1.0, float(timeout_sec)) * 1000))
            wait_res = int(kernel32.WaitForSingleObject(handle, wait_ms))
            if wait_res == WAIT_OBJECT_0:
                return True, True, ""
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and int(exit_code.value) != STILL_ACTIVE:
                return True, True, ""
            return True, False, f"句柄强停 PID {pid} 等待退出超时"
        finally:
            kernel32.CloseHandle(handle)

    identity = _verify_daemon_process_identity(pid, state, state_path)
    if identity is not True:
        return identity, False, ""
    if not _is_pid_alive(pid):
        return True, True, ""
    return (
        True,
        False,
        f"非 Windows 平台未持有受控进程句柄，拒绝向裸 PID {pid} 发送强制信号（优雅停机未在时限内退出）",
    )


def _terminate_process_tree(pid: int) -> None:
    """兼容导出：强制终止指定 PID 进程（仅在外部明确调用时使用；daemon 停止已改用句柄绑定路径）。"""
    if not isinstance(pid, int) or pid <= 0:
        return
    if sys.platform.startswith("win"):
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
    else:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(pid, signal.SIGKILL)


def _is_pid_alive(pid: int) -> bool:
    """纯标准库探测目标 PID 是否仍存活（Windows 使用 OpenProcess/GetExitCodeProcess）。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = kernel32.GetLastError()
                # ERROR_ACCESS_DENIED (5) 表示进程存在但无权查询；ERROR_INVALID_PARAMETER (87) 表示不存在
                return err == 5
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _daemon_rpc(
    host: str,
    port: int,
    token: str,
    req: dict[str, Any],
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    """向本机 TCP JSONL 视频 daemon 发起单次短连接 RPC（发送 1 行 JSON，读取 1 行 JSON）。"""
    raw_host = str(host or "127.0.0.1").strip() or "127.0.0.1"
    target_host = _normalize_loopback_host(raw_host)
    if target_host is None:
        raise ValueError(f"拒绝连接非本机环回 daemon 地址: {raw_host!r}")
    payload = dict(req)
    payload["token"] = str(token)
    line_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    timeout = max(0.5, float(timeout_sec))
    with socket.create_connection((target_host, int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(line_bytes)
        with sock.makefile("r", encoding="utf-8", errors="replace") as reader:
            raw = reader.readline()
    if not raw:
        raise EOFError("daemon closed TCP connection without response")
    obj = json.loads(raw.strip())
    if not isinstance(obj, dict):
        raise ValueError(f"daemon returned non-object JSON: {type(obj).__name__}")
    return obj


def _cleanup_stale_state_file(state_path: Path, pid: int) -> None:
    if pid <= 0 or not _is_pid_alive(pid):
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)


def _current_default_profile() -> str:
    offline = resolve_default_gflow_profile_offline("")
    if offline:
        return offline
    python = _resolve_gflow_venv_python("")
    if not python:
        return ""
    # Fallback to the installed SDK's local config and single-profile discovery rules.
    try:
        resolved = subprocess.run(
            [python, "-B", "-c", "from gflow_cli.profile_store import get_default_profile; print(get_default_profile() or '')"],
            capture_output=True, text=True, timeout=5, env=flow_subprocess_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return resolved.stdout.strip() if resolved.returncode == 0 else ""


def _daemon_capabilities_match(pong: dict[str, Any], *, profile: str | None, engine: str, mock_ipc: bool | None) -> bool:
    is_mock = pong.get("mock_ipc") is True
    actual_engine = pong.get("engine")
    if mock_ipc is not None and is_mock != mock_ipc:
        return False
    if profile is not None:
        expected_profile = str(profile).strip() or _current_default_profile()
        if expected_profile and str(pong.get("profile") or "").strip() != expected_profile:
            return False
    if engine != "auto" and actual_engine != engine:
        return False
    if (not isinstance(actual_engine, str) or not actual_engine.strip() or actual_engine == "auto") and not (is_mock and actual_engine == "auto"):
        return False
    try:
        bounded = (0 < float(pong["idle_timeout_sec"]) <= DAEMON_IDLE_TIMEOUT
                   and 0 < int(pong["page_max_mints"]) <= 30
                   and 0 < float(pong["page_max_age_sec"]) <= 3600)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    version = pong.get("gflow_version")
    return (bounded and (version == "mock" if is_mock else supported_gflow_version(version))
            and pong.get("visibility") == "headed" and pong.get("transport") == "ui_automation"
            and pong.get("chrome_channel") == "chrome")


def probe_video_daemon(
    state_path: Path,
    check_health: bool = True,
    timeout_sec: float = 5.0,
    *, profile: str | None = None, engine: str = "auto", mock_ipc: bool | None = None,
    governor: TrafficGovernor | None = None,
) -> dict[str, Any] | None:
    """探测常驻视频 daemon 是否存活及健康；离线或死进程时清理陈旧 state 文件并返回 None。"""
    if not state_path.is_file():
        return None
    state = load_json_safe(state_path, default=None)
    if not isinstance(state, dict):
        return None
    pid = int(state.get("pid") or 0)
    raw_host = str(state.get("host") or "127.0.0.1").strip() or "127.0.0.1"
    state_host_norm = _normalize_loopback_host(raw_host)
    try:
        port = int(state.get("port") or 0)
    except (TypeError, ValueError):
        return None
    token = str(state.get("token") or "").strip()
    if state_host_norm is None:
        return None
    if port <= 0 or port > 65535 or not token:
        _cleanup_stale_state_file(state_path, pid)
        return None
    if pid > 0 and not _is_pid_alive(pid):
        _cleanup_stale_state_file(state_path, pid)
        return None

    try:
        ping_res = _daemon_rpc(state_host_norm, port, token, {"op": "ping"}, timeout_sec=timeout_sec)
    except (OSError, TimeoutError, ValueError, RuntimeError):
        _cleanup_stale_state_file(state_path, pid)
        return None

    if not ping_res.get("ok") or ping_res.get("event") != "pong":
        return None

    raw_pong_host = ping_res.get("host")
    if raw_pong_host is not None and str(raw_pong_host).strip() != "":
        pong_host_norm = _normalize_loopback_host(str(raw_pong_host))
        if pong_host_norm is None or pong_host_norm != state_host_norm:
            return None
    raw_pong_port = ping_res.get("port")
    if raw_pong_port is not None and str(raw_pong_port).strip() != "":
        try:
            pong_port = int(raw_pong_port)
        except (TypeError, ValueError):
            return None
        if pong_port != port:
            return None
    raw_pong_pid = ping_res.get("pid")
    if pid > 0 and raw_pong_pid is not None and str(raw_pong_pid).strip() != "":
        try:
            if int(raw_pong_pid) != pid:
                return None
        except (TypeError, ValueError):
            return None
    handshake_ok = _daemon_capabilities_match(ping_res, profile=profile, engine=engine, mock_ipc=mock_ipc)
    if governor is not None and ping_res.get("ledger_path"):
        handshake_ok = handshake_ok and Path(ping_res["ledger_path"]).resolve() == governor.ledger_path.resolve()
    healthy = handshake_ok
    url = ""
    detail = "pong ok" if handshake_ok else "daemon 握手不合规"
    browser_engine = str(ping_res.get("browser_engine") or state.get("browser_engine") or state.get("engine") or "auto").strip().lower()
    jobs_run = int(
        ping_res.get("jobs_run")
        if ping_res.get("jobs_run") is not None
        else (state.get("jobs_run") or 0)
    )

    if check_health and handshake_ok and (governor or TrafficGovernor()).network_block() is not None:
        healthy, detail = False, "账本熔断，跳过探活"
    elif check_health and handshake_ok:
        try:
            hc_res = _daemon_rpc(
                state_host_norm,
                port,
                token,
                {"op": "health_check"},
                timeout_sec=max(float(timeout_sec), 10.0),
            )
            healthy = bool(hc_res.get("ok", True) and hc_res.get("healthy", False))
            url = str(hc_res.get("url") or "")
            detail = str(hc_res.get("detail") or "")
            if hc_res.get("browser_engine"):
                browser_engine = str(hc_res["browser_engine"]).strip().lower()
            if hc_res.get("jobs_run") is not None:
                jobs_run = int(hc_res["jobs_run"])
        except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
            if pid > 0 and not _is_pid_alive(pid):
                _cleanup_stale_state_file(state_path, pid)
                return None
            healthy = False
            detail = f"health_check RPC 失败: {exc}"

    return {
        "alive": True,
        "healthy": healthy,
        "handshake_ok": handshake_ok,
        "capabilities": ping_res.get("capabilities", ["generate_video", "upscale_video"]),
        "chrome_launch_id": str(ping_res.get("chrome_launch_id") or ""),
        **{k: ping_res.get(k) for k in ("visibility", "transport", "chrome_channel", "gflow_version", "page_max_mints", "page_max_age_sec")},
        "pid": int(ping_res.get("pid") or pid),
        "host": state_host_norm,
        "port": port,
        "token": token,
        "profile": str(ping_res.get("profile") or state.get("profile") or ""),
        "requested_profile": ping_res.get("requested_profile", state.get("requested_profile")),
        "engine": str(ping_res.get("engine") or ""),
        "browser_engine": browser_engine or "auto",
        "jobs_run": jobs_run,
        "uptime_sec": ping_res.get("uptime_sec"),
        "started_at": state.get("started_at"),
        "started_iso": state.get("started_iso"),
        "last_active_at": ping_res.get("last_active_at", state.get("last_active_at")),
        "last_active_iso": ping_res.get("last_active_iso", state.get("last_active_iso")),
        "idle_timeout_sec": float(
            ping_res.get("idle_timeout_sec")
            if ping_res.get("idle_timeout_sec") is not None
            else (state.get("idle_timeout_sec") or 0.0)
        ),
        "mock_ipc": bool(ping_res.get("mock_ipc", state.get("mock_ipc", False))),
        "url": url,
        "detail": detail,
        "state_file": str(state_path),
    }


def _read_log_tail(log_path: Path, max_chars: int = 1200) -> str:
    try:
        if log_path.is_file():
            return log_path.read_text(encoding="utf-8", errors="replace")[-max_chars:]
    except OSError:
        pass
    return ""


def _spawn_video_daemon_process(
    cmd: list[str],
    env: dict[str, str],
    resolved_log: Path,
    *,
    allow_breakaway: bool = True,
) -> tuple[subprocess.Popen[Any], bool | None]:
    """启动 flow_video_worker TCP daemon 子进程；Windows 后台模式优先尝试脱离宿主 Job Object，遇 WinError 5 安全回退。"""
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    job_breakaway: bool | None = None
    with open(resolved_log, "a", encoding="utf-8", errors="replace") as log_fh:
        popen_kwargs["stdout"] = log_fh
        popen_kwargs["stderr"] = subprocess.STDOUT
        if os.name == "nt":
            # 严格禁止与 DETACHED_PROCESS 混用
            base_flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            if allow_breakaway:
                breakaway_flag = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000))
                try:
                    proc = subprocess.Popen(
                        cmd,
                        creationflags=base_flags | breakaway_flag,
                        **popen_kwargs,
                    )
                    job_breakaway = True
                except OSError as exc:
                    if getattr(exc, "winerror", None) != 5 and not isinstance(exc, PermissionError):
                        raise
                    job_breakaway = False
                    proc = subprocess.Popen(
                        cmd,
                        creationflags=base_flags,
                        **popen_kwargs,
                    )
            else:
                proc = subprocess.Popen(
                    cmd,
                    creationflags=base_flags,
                    **popen_kwargs,
                )
        else:
            popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
    return proc, job_breakaway


def _launch_video_daemon(
    python_exe: str | Path,
    worker_script: str | Path,
    *,
    profile: str = "",
    engine: str = "auto",
    state_path: Path | None = None,
    log_path: Path | None = None,
    idle_timeout_sec: float = DAEMON_IDLE_TIMEOUT,
    mock_ipc: bool = False,
    startup_timeout: float = 120.0,
    out_dir: str | Path = ".",
    page_max_mints: int = DAEMON_PAGE_MAX_MINTS,
    page_max_age_sec: float = DAEMON_PAGE_MAX_AGE,
    governor: TrafficGovernor | None = None,
    policy: TrafficPolicy | None = None,
    allow_breakaway: bool = True,
) -> tuple[subprocess.Popen[Any] | None, dict[str, Any]]:
    """启动或复用跨波常驻热会话 daemon，返回 (新启动的子进程或None, 健康信息字典)。"""
    governor = governor or TrafficGovernor()
    eff_profile = str(profile or "").strip() or _current_default_profile()
    resolved_state = state_path or _resolve_daemon_state_path(eff_profile, governor=governor)
    resolved_log = log_path or _resolve_daemon_log_path(eff_profile, resolved_state)

    if not mock_ipc and (blocked := governor.network_block()) is not None:
        raise VideoWarmSessionStartupError(blocked[1], exit_code=blocked[0])
    if not (0 < idle_timeout_sec <= DAEMON_IDLE_TIMEOUT and 0 < page_max_mints <= 30 and 0 < page_max_age_sec <= 3600):
        raise VideoWarmSessionStartupError("daemon 热窗必须有界", exit_code=EXIT_VALIDATION_ERROR)
    existing = probe_video_daemon(resolved_state, profile=eff_profile, engine=engine, mock_ipc=mock_ipc, governor=governor)
    if existing and existing.get("alive"):
        if existing.get("healthy"):
            return None, {**existing, "ok": True, "already_running": True, "log_file": str(resolved_log)}
        raise VideoWarmSessionStartupError("现有 daemon 握手或探活失败，请先人工停机", exit_code=EXIT_HARD_BLOCK)

    _require_chrome_launch(governor, policy or TrafficPolicy())
    token = secrets.token_hex(24)
    launch_id = secrets.token_hex(16)
    resolved_state.parent.mkdir(parents=True, exist_ok=True)
    resolved_log.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(python_exe),
        str(worker_script),
        "--serve-tcp",
        "--profile",
        str(eff_profile or ""),
        "--browser-engine",
        str(engine or "auto"),
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--state-file",
        str(resolved_state),
        "--auth-token",
        token,
        "--launch-id",
        launch_id,
        "--idle-timeout-sec",
        str(float(idle_timeout_sec)),
        "--out-dir",
        str(out_dir),
        "--page-max-mints",
        str(int(page_max_mints)),
        "--page-max-age-sec",
        str(float(page_max_age_sec)),
    ]
    if mock_ipc:
        cmd.append("--mock-ipc")

    try:
        env = flow_subprocess_env(
            {"FLOW_WORKSPACE_LEDGER_PATH": str(governor.ledger_path)},
            profile="" if mock_ipc else eff_profile,
            verify_egress=not mock_ipc,
        )
    except AccountIsolationError as exc:
        raise VideoWarmSessionStartupError(str(exc), exit_code=EXIT_HARD_BLOCK) from exc
    proc, job_breakaway = _spawn_video_daemon_process(cmd, env, resolved_log, allow_breakaway=allow_breakaway)

    deadline = time.monotonic() + max(1.0, float(startup_timeout))
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            tail = _read_log_tail(resolved_log)
            raise VideoWarmSessionStartupError(
                f"flow_video_worker daemon 提前退出 (exit={rc}): {tail}",
                exit_code=EXIT_HARD_BLOCK,
                stderr=tail,
            )
        st = load_json_safe(resolved_state, default=None)
        if isinstance(st, dict) and str(st.get("token") or "") == token and int(st.get("port") or 0) > 0:
            probe = probe_video_daemon(resolved_state, timeout_sec=10.0, profile=eff_profile, engine=engine, mock_ipc=mock_ipc, governor=governor)
            if probe and probe.get("healthy"):
                info = {
                    **probe,
                    "ok": True,
                    "already_running": False,
                    "log_file": str(resolved_log),
                }
                if job_breakaway is not None:
                    info["job_breakaway"] = job_breakaway
                return proc, info
        time.sleep(0.1)

    _terminate_popen_safely(proc, timeout_sec=6.0)
    tail = _read_log_tail(resolved_log)
    raise VideoWarmSessionStartupError(
        f"flow_video_worker daemon 启动超时 ({startup_timeout}s): {tail}",
        exit_code=EXIT_HARD_BLOCK,
        stderr=tail,
    )


def _start_video_daemon_with_proc(
    python_exe: str | Path,
    worker_script: str | Path,
    *,
    profile: str = "",
    engine: str = "auto",
    state_path: Path | None = None,
    log_path: Path | None = None,
    idle_timeout_sec: float = DAEMON_IDLE_TIMEOUT,
    mock_ipc: bool = False,
    startup_timeout: float = 120.0,
    out_dir: str | Path = ".",
    page_max_mints: int = DAEMON_PAGE_MAX_MINTS,
    page_max_age_sec: float = DAEMON_PAGE_MAX_AGE,
    governor: TrafficGovernor | None = None,
    policy: TrafficPolicy | None = None,
) -> tuple[subprocess.Popen[Any] | None, dict[str, Any]]:
    """启动或复用跨波常驻视频热会话 daemon，同时返回可能持有的子进程句柄供安全强停使用。"""
    proc, info = _launch_video_daemon(
        python_exe,
        worker_script,
        profile=profile,
        engine=engine,
        state_path=state_path,
        log_path=log_path,
        idle_timeout_sec=idle_timeout_sec,
        mock_ipc=mock_ipc,
        startup_timeout=startup_timeout,
        out_dir=out_dir,
        page_max_mints=page_max_mints,
        page_max_age_sec=page_max_age_sec,
        governor=governor,
        policy=policy,
        allow_breakaway=True,
    )
    if proc is not None:
        threading.Thread(target=proc.wait, daemon=True).start()
        if info.get("job_breakaway") is False:
            print(
                "[Flow热会话提示] 宿主 Windows Job Object 不允许后台进程脱离（WinError 5），本命令退出后常驻 daemon 可能被宿主回收；"
                "跨命令长期复用请改用 'daemon serve' 在独立终端或 IsDaemon=true 后台服务中托管。",
                file=sys.stderr,
            )
    return proc, info


def start_video_daemon(
    python_exe: str | Path,
    worker_script: str | Path,
    *,
    profile: str = "",
    engine: str = "auto",
    state_path: Path | None = None,
    log_path: Path | None = None,
    idle_timeout_sec: float = DAEMON_IDLE_TIMEOUT,
    mock_ipc: bool = False,
    startup_timeout: float = 120.0,
    out_dir: str | Path = ".",
    page_max_mints: int = DAEMON_PAGE_MAX_MINTS,
    page_max_age_sec: float = DAEMON_PAGE_MAX_AGE,
    governor: TrafficGovernor | None = None,
    policy: TrafficPolicy | None = None,
) -> dict[str, Any]:
    """启动或复用跨波常驻视频热会话 daemon，脱离父进程安全运行并轮询至就绪。"""
    _, info = _start_video_daemon_with_proc(
        python_exe,
        worker_script,
        profile=profile,
        engine=engine,
        state_path=state_path,
        log_path=log_path,
        idle_timeout_sec=idle_timeout_sec,
        mock_ipc=mock_ipc,
        startup_timeout=startup_timeout,
        out_dir=out_dir,
        page_max_mints=page_max_mints,
        page_max_age_sec=page_max_age_sec,
        governor=governor,
        policy=policy,
    )
    return info


def stop_video_daemon(
    state_path: Path,
    timeout_sec: float = 20.0,
    *,
    proc: subprocess.Popen[Any] | None = None,
    expected_pid: int = 0,
    expected_token: str = "",
    expected_launch_id: str = "",
) -> dict[str, Any]:
    """优雅关闭常驻视频 daemon；持句柄优先按句柄停机，附着既有 daemon 时绑定内核句柄验真，杜绝 PID 复用误杀与假阳性回执。"""
    if proc is not None:
        proc_pid = int(getattr(proc, "pid", 0) or expected_pid or 0)
        was_running = bool(proc.poll() is None)
        state = load_json_safe(state_path, default=None) if state_path.is_file() else None
        state_matches = _state_matches_daemon_instance(
            state,
            expected_pid=proc_pid,
            expected_token=str(expected_token or "").strip(),
            expected_launch_id=str(expected_launch_id or "").strip(),
        )
        jobs_run = int(state.get("jobs_run") or 0) if (state_matches and isinstance(state, dict)) else 0
        state_token = str(state.get("token") or "").strip() if (state_matches and isinstance(state, dict)) else str(expected_token or "").strip()
        state_launch = str(state.get("chrome_launch_id") or "").strip() if (state_matches and isinstance(state, dict)) else str(expected_launch_id or "").strip()
        rpc_error = ""

        if was_running and state_matches and isinstance(state, dict):
            raw_host_p = str(state.get("host") or "127.0.0.1").strip() or "127.0.0.1"
            norm_host_p = _normalize_loopback_host(raw_host_p)
            port = int(state.get("port") or 0)
            if norm_host_p is not None and port > 0 and state_token:
                try:
                    shut = _daemon_rpc(
                        norm_host_p,
                        port,
                        state_token,
                        {"op": "shutdown"},
                        timeout_sec=min(5.0, float(timeout_sec)),
                    )
                    if isinstance(shut, dict) and shut.get("jobs_run") is not None:
                        jobs_run = int(shut["jobs_run"])
                except Exception as exc:
                    rpc_error = f"{type(exc).__name__}: {exc}"

            grace_deadline = time.monotonic() + min(10.0, max(1.0, float(timeout_sec) * 0.6))
            while time.monotonic() < grace_deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)

        if proc.poll() is None:
            _terminate_popen_safely(proc, timeout_sec=max(2.0, float(timeout_sec) * 0.4))

        stopped = proc.poll() is not None
        if stopped:
            _unlink_state_if_matches(
                state_path,
                expected_pid=proc_pid,
                expected_token=state_token,
                expected_launch_id=state_launch,
            )
        res_proc: dict[str, Any] = {
            "ok": stopped,
            "stopped": stopped,
            "was_running": was_running,
            "identity_verified": True,
            "pid": proc_pid,
            "jobs_run": jobs_run,
            "state_file": str(state_path),
        }
        if not stopped:
            res_proc["error"] = f"句柄强停 daemon (PID {proc_pid}) 失败，子进程仍存活"
        if rpc_error:
            res_proc["rpc_error"] = rpc_error
        return res_proc

    exp_token_clean = str(expected_token or "").strip()
    exp_launch_clean = str(expected_launch_id or "").strip()
    has_expected_identity = bool(expected_pid > 0 or exp_token_clean or exp_launch_clean)
    if not state_path.is_file():
        if has_expected_identity:
            return {
                "ok": False,
                "stopped": False,
                "was_running": bool(expected_pid > 0 and _is_pid_alive(expected_pid)),
                "identity_verified": False,
                "pid": int(expected_pid or 0),
                "error": (
                    f"附着 daemon 实例 state 文件已缺失 ({state_path})，且未持有受控进程句柄，"
                    "无法凭实例绑定证据确认目标 daemon 已安全退出"
                ),
                "state_file": str(state_path),
            }
        return {
            "ok": True,
            "stopped": True,
            "was_running": False,
            "identity_verified": True,
            "state_file": str(state_path),
        }

    state = load_json_safe(state_path, default={}) or {}
    if not isinstance(state, dict):
        return {
            "ok": False,
            "stopped": False,
            "was_running": False,
            "identity_verified": False,
            "error": f"daemon state 文件格式损坏，拒绝盲停: {state_path}",
            "state_file": str(state_path),
        }
    pid = int(state.get("pid") or 0)
    raw_host = str(state.get("host") or "127.0.0.1").strip() or "127.0.0.1"
    host = _normalize_loopback_host(raw_host)
    port = int(state.get("port") or 0)
    token = str(state.get("token") or "").strip()
    launch_id = str(state.get("chrome_launch_id") or "").strip()
    jobs_run = int(state.get("jobs_run") or 0)

    if host is None:
        return {
            "ok": False,
            "stopped": False,
            "was_running": False,
            "identity_verified": False,
            "pid": pid,
            "jobs_run": jobs_run,
            "error": f"daemon state 中的 host={raw_host!r} 非本机环回地址，拒绝连接与强停",
            "state_file": str(state_path),
        }

    if has_expected_identity:
        if not _state_matches_daemon_instance(
            state,
            expected_pid=expected_pid,
            expected_token=exp_token_clean,
            expected_launch_id=exp_launch_clean,
        ):
            return {
                "ok": False,
                "stopped": False,
                "was_running": False,
                "identity_verified": False,
                "pid": pid,
                "jobs_run": jobs_run,
                "error": "daemon state 已被新实例替换，拒绝按旧实例凭证强停",
                "state_file": str(state_path),
            }

    was_running = bool(pid > 0 and _is_pid_alive(pid))
    rpc_verified = False
    rpc_error = ""

    if port > 0 and token:
        try:
            shut = _daemon_rpc(
                host,
                port,
                token,
                {"op": "shutdown"},
                timeout_sec=min(5.0, float(timeout_sec)),
            )
            if isinstance(shut, dict) and (shut.get("ok") or shut.get("event") == "bye"):
                rpc_verified = True
                if shut.get("jobs_run") is not None:
                    jobs_run = int(shut["jobs_run"])
                was_running = True
            else:
                rpc_error = f"unexpected shutdown reply: {shut!r}"
        except Exception as exc:
            rpc_error = f"{type(exc).__name__}: {exc}"

    grace_deadline = time.monotonic() + min(10.0, max(1.0, float(timeout_sec) * 0.6))
    while time.monotonic() < grace_deadline:
        state_gone = not state_path.is_file()
        proc_dead = pid <= 0 or not _is_pid_alive(pid)
        if state_gone and proc_dead:
            if has_expected_identity and pid <= 0 and not rpc_verified:
                break
            return {
                "ok": True,
                "stopped": True,
                "was_running": was_running,
                "identity_verified": True if (rpc_verified or (has_expected_identity and pid > 0)) else None,
                "pid": pid,
                "jobs_run": jobs_run,
                "state_file": str(state_path),
            }
        if proc_dead and not rpc_verified:
            break
        time.sleep(0.1)

    if has_expected_identity and pid <= 0 and not rpc_verified:
        return {
            "ok": False,
            "stopped": False,
            "was_running": False,
            "identity_verified": False,
            "pid": int(expected_pid or 0),
            "jobs_run": jobs_run,
            "rpc_error": rpc_error,
            "error": "附着 daemon state 缺少有效 PID 且优雅停机 RPC 未确认，无法核验实例退出",
            "state_file": str(state_path),
        }

    identity_verified: bool | None = True if rpc_verified else None
    term_detail = ""
    if pid > 0 and _is_pid_alive(pid):
        # 无论是否收到过普通 shutdown ACK，强停前均强制绑定实例身份（绝不按裸 PID 盲杀）
        identity_verified, stopped_now, term_detail = _verify_and_terminate_daemon_pid(
            pid,
            state,
            state_path,
            timeout_sec=max(1.0, float(timeout_sec) * 0.4),
        )
        if identity_verified is not True:
            err_msg = term_detail or (
                f"PID {pid} 进程身份不匹配（疑似陈旧 state 遇到 PID 复用），已拒绝强杀并保留现场诊断"
                if identity_verified is False
                else f"无法确认 PID {pid} 为目标 Flow daemon（RPC: {rpc_error or '无响应'}），已拒绝强杀"
            )
            return {
                "ok": False,
                "stopped": False,
                "was_running": False if identity_verified is False else was_running,
                "identity_verified": identity_verified,
                "pid": pid,
                "jobs_run": jobs_run,
                "rpc_error": rpc_error,
                "error": err_msg,
                "state_file": str(state_path),
            }
        still_alive = not stopped_now
    else:
        still_alive = False

    if not still_alive:
        _unlink_state_if_matches(
            state_path,
            expected_pid=pid,
            expected_token=token,
            expected_launch_id=launch_id,
        )
    res: dict[str, Any] = {
        "ok": not still_alive,
        "stopped": not still_alive,
        "was_running": was_running,
        "identity_verified": identity_verified,
        "pid": pid,
        "jobs_run": jobs_run,
        "state_file": str(state_path),
    }
    if still_alive:
        res["error"] = term_detail or f"强停 PID {pid} 超时，进程仍存活"
    if rpc_error:
        res["rpc_error"] = rpc_error
    return res


_COLD_DISABLED = "已禁用冷启模式：多次冷启 Chrome 极易触发 WAF，请使用共享热会话 daemon/warm。"
_SESSION_FIX = "请检查 worker 和 gflow 所属 uv/venv Python（可通过 --gflow-python 指定）。"
_LEGACY_VIDEO_CAPABILITIES = ("generate_video", "upscale_video")


def _require_chrome_launch(governor: TrafficGovernor, policy: TrafficPolicy) -> None:
    if (blocked := governor.network_block()) is not None:
        raise VideoWarmSessionStartupError(blocked[1], exit_code=blocked[0])
    allowed, reason, _ = governor.check_chrome_launch_allowed(policy)
    if not allowed:
        raise VideoWarmSessionStartupError(reason, exit_code=EXIT_TRAFFIC_CAP)


def _require_daemon_capability(info: dict[str, Any], operation: str) -> None:
    if not info.get("healthy"):
        raise VideoWarmSessionStartupError(
            "现有共享 daemon 不健康或 profile、引擎不匹配，请检查 daemon status。", EXIT_HARD_BLOCK
        )
    capabilities = info.get("capabilities", _LEGACY_VIDEO_CAPABILITIES)
    if not isinstance(capabilities, (list, tuple)) or operation not in capabilities:
        raise VideoWarmSessionStartupError(
            f"现有 daemon 不支持 {operation}，请在可启动时手动更新共享 daemon。", EXIT_HARD_BLOCK
        )


def _uses_local_stub(args, gflow_bin: str) -> bool:
    return bool(
        getattr(args, "gflow_bin", "") and gflow_bin
        and Path(gflow_bin).is_file()
        and not _is_real_gflow_binary(gflow_bin) and not getattr(args, "worker_mock_ipc", False)
    )


def _explicit_cold_block(args, gflow_bin: str) -> bool:
    if getattr(args, "session_mode", "auto") == "cold" and not _uses_local_stub(args, gflow_bin):
        print(_COLD_DISABLED, file=sys.stderr)
        return True
    return False


def _select_session_mode(args, gflow_bin, daemon_info, operation, *, auto_mode="warm"):
    requested = getattr(args, "session_mode", "auto")
    if _uses_local_stub(args, gflow_bin):
        return "cold"
    if daemon_info:
        _require_daemon_capability(daemon_info, operation)
        return "daemon"
    return auto_mode if requested == "auto" else requested


def _worker_python(args, gflow_bin: str, worker_script: Path) -> str | None:
    if not worker_script.is_file():
        return None
    explicit = str(getattr(args, "gflow_python", "") or "").strip()
    if getattr(args, "worker_mock_ipc", False):
        return str(Path(explicit).resolve()) if explicit and Path(explicit).is_file() else sys.executable
    return _resolve_gflow_venv_python(gflow_bin, explicit)


def _job_daemon_probe(args, governor, *, profile=None):
    if getattr(args, "dry_run", False):
        return None
    eff_profile = _cli_or_default_profile(args) if profile is None else profile
    return probe_video_daemon(
        _resolve_daemon_state_path(eff_profile, getattr(args, "daemon_state_file", ""), governor=governor),
        profile=eff_profile, engine=getattr(args, "browser_engine", "auto"),
        mock_ipc=bool(getattr(args, "worker_mock_ipc", False)), governor=governor,
    )


def _start_job_session(
    args, mode, gflow_bin, governor, policy, operation, out_dir, *,
    profile=None, warm_factory=None, warm_script=None, warm_engine=None,
):
    eff_profile = _cli_or_default_profile(args) if profile is None else profile
    worker_script = SCRIPT_DIR / "flow_video_worker.py"
    options = dict(
        profile=eff_profile, browser_engine=getattr(args, "browser_engine", "auto"),
        out_dir=out_dir, mock_ipc=bool(getattr(args, "worker_mock_ipc", False)),
        page_max_mints=int(getattr(args, "page_max_mints", DAEMON_PAGE_MAX_MINTS)),
        page_max_age_sec=float(getattr(args, "page_max_age_sec", DAEMON_PAGE_MAX_AGE)),
    )
    try:
        if mode == "daemon":
            return VideoDaemonSessionClient.connect_or_start(
                _worker_python(args, gflow_bin, worker_script), worker_script,
                governor=governor, policy=policy, operation=operation,
                state_path=_resolve_daemon_state_path(eff_profile, getattr(args, "daemon_state_file", ""), governor=governor),
                idle_timeout_sec=float(getattr(args, "daemon_idle_timeout", DAEMON_IDLE_TIMEOUT)),
                **options,
            )
        worker_script = warm_script or worker_script
        python_exe = _worker_python(args, gflow_bin, worker_script)
        if not python_exe:
            raise VideoWarmSessionStartupError("无法启动热会话", EXIT_HARD_BLOCK)
        _require_chrome_launch(governor, policy)
        if warm_engine and options["browser_engine"] == "auto":
            options["browser_engine"] = warm_engine
        launch_id = secrets.token_hex(16)
        return (warm_factory or VideoWarmSessionClient)(
            python_exe, worker_script, ledger_path=governor.ledger_path,
            chrome_launch_id=launch_id, **options,
        )
    except (RuntimeError, OSError, ValueError, EOFError) as exc:
        rc = getattr(exc, "exit_code", EXIT_HARD_BLOCK)
        if rc in {EXIT_TRAFFIC_CAP, EXIT_AUTH_OR_CAPTCHA}:
            raise
        raise VideoWarmSessionStartupError(f"{exc} {_SESSION_FIX}", EXIT_HARD_BLOCK) from exc


def _session_telemetry(worker, mode: str) -> dict[str, Any]:
    if mode == "cold":
        return {"session_mode": "cold", "chrome_launch": False}
    launched = bool(worker and not getattr(worker, "already_running", False) and worker.calls_sent == 0)
    result = {"session_mode": f"{mode}_{'init' if launched else 'reused'}", "chrome_launch": launched}
    if launched:
        result["chrome_launch_id"] = getattr(worker, "chrome_launch_id", "")
    return result


def _cli_or_default_profile(args) -> str:
    return str(getattr(args, "profile", "") or "").strip() or _current_default_profile()


def _flow_lock_path(args, governor, *, profile: str | None = None) -> Path:
    return resolve_profile_lock_path(
        governor.ledger_path,
        getattr(args, "lock_path", ""),
        profile=_cli_or_default_profile(args) if profile is None else profile,
    )


class VideoWarmSessionStartupError(RuntimeError):
    """视频热会话 worker 启动或握手失败异常。"""

    def __init__(self, message: str, exit_code: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)
        self.stderr = stderr
        self.request_sent = False


class VideoWarmSessionClient:
    """单波持久化 Chrome/FlowApiClient 视频生成 JSONL IPC 客户端（零自动重试，保障关闭）。"""

    def __init__(
        self,
        python_exe: str | Path,
        worker_script: str | Path,
        *,
        profile: str = "",
        browser_engine: str = "auto",
        out_dir: str | Path = ".",
        mock_ipc: bool = False,
        startup_timeout: float = 120.0,
        page_max_mints: int = DAEMON_PAGE_MAX_MINTS,
        page_max_age_sec: float = DAEMON_PAGE_MAX_AGE,
        ledger_path: Path = DEFAULT_LEDGER_PATH,
        chrome_launch_id: str = "",
    ) -> None:
        self.chrome_launch_id = chrome_launch_id
        self.cmd: list[str] = [
            str(python_exe),
            str(worker_script),
            "--browser-engine",
            str(browser_engine or "auto"),
            "--out-dir",
            str(out_dir),
            "--page-max-mints",
            str(int(page_max_mints)),
            "--page-max-age-sec",
            str(float(page_max_age_sec)),
        ]
        if profile:
            self.cmd.extend(["--profile", str(profile)])
        if mock_ipc:
            self.cmd.append("--mock-ipc")
        if chrome_launch_id:
            self.cmd.extend(["--launch-id", chrome_launch_id])

        eff_profile = str(profile or "").strip() or _current_default_profile()
        try:
            env = flow_subprocess_env(
                {"FLOW_WORKSPACE_LEDGER_PATH": str(ledger_path)},
                profile="" if mock_ipc else eff_profile,
                verify_egress=not mock_ipc,
            )
        except AccountIsolationError as exc:
            raise VideoWarmSessionStartupError(str(exc), exit_code=EXIT_HARD_BLOCK) from exc

        self.proc: subprocess.Popen[str] | None = subprocess.Popen(
            self.cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        self._closed = False
        self.is_daemon = False
        self.mock_ipc = bool(mock_ipc)
        self.calls_sent = 0
        self._out_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: deque[str] = deque(maxlen=80)
        self._stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

        try:
            ready = self._read_json_line(startup_timeout)
        except TimeoutError as exc:
            self.close()
            raise VideoWarmSessionStartupError(
                f"flow_video_worker 启动握手超时: {exc}",
                exit_code=9,
                stderr=self.stderr_tail(),
            ) from exc
        except EOFError as exc:
            rc = self._wait_exit_code(2.0)
            tail = self.stderr_tail()
            self.close()
            raise VideoWarmSessionStartupError(
                f"flow_video_worker 提前退出 (exit={rc}): {tail}",
                exit_code=rc or 1,
                stderr=tail,
            ) from exc

        if not ready.get("ok") or ready.get("event") != "ready":
            rc = int(ready.get("exit_code") or self._wait_exit_code(2.0) or 1)
            msg = str(ready.get("stderr") or ready.get("error_type") or "worker ready 握手失败")
            self.close()
            raise VideoWarmSessionStartupError(msg, exit_code=rc, stderr=msg)
        self.ready_info = ready
        self.profile = str(ready.get("profile") or profile or "").strip()

    def _pump_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            self._out_q.put(None)
            return
        try:
            for line in proc.stdout:
                self._out_q.put(line)
        except Exception:
            pass
        finally:
            self._out_q.put(None)

    def _pump_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                self._stderr_lines.append(line.rstrip("\r\n"))
        except Exception:
            pass

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines)[-800:]

    def _wait_exit_code(self, timeout: float = 2.0) -> int:
        if self.proc is None:
            return 0
        try:
            return int(self.proc.wait(timeout=timeout))
        except subprocess.TimeoutExpired:
            return 1

    def _read_json_line(self, timeout: float, *, strict_response: bool = False) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"timed out after {timeout}s")
            try:
                raw = self._out_q.get(timeout=rem)
            except queue.Empty as exc:
                raise TimeoutError(f"timed out after {timeout}s") from exc
            if raw is None:
                raise EOFError("worker stdout closed")
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
                if strict_response:
                    raise ValueError(f"worker 返回非对象响应: {type(obj).__name__}")
            except json.JSONDecodeError:
                if strict_response:
                    raise
                self._stderr_lines.append(f"[non-json stdout] {s[:200]}")

    def _send_op(self, op_name: str, payload: dict[str, Any], timeout: float = 900.0) -> dict[str, Any]:
        """向单波 warm worker 发送单条 JSONL 操作并阻塞等待响应（严禁自动重试）。"""
        if self._closed or self.proc is None or self.proc.stdin is None or getattr(self.proc.stdin, "closed", False) is True:
            return {"ok": False, "exit_code": 15, "request_sent": False,
                    "session_dead": True, "stderr": "worker stdin 已关闭"}
        msg = json.dumps({"op": op_name, **payload}, ensure_ascii=False) + "\n"
        try:
            self.proc.stdin.write(msg)
            self.proc.stdin.flush()
            self.calls_sent += 1
        except (OSError, ValueError) as exc:
            rc = self._wait_exit_code(2.0)
            return {
                "ok": False,
                "exit_code": 15,
                "stderr": f"写入 worker stdin 失败: {exc} (exit={rc})\n{self.stderr_tail()}",
                "request_sent": None,
                "next_action": "reconcile",
                "session_dead": True,
            }
        try:
            return self._read_json_line(float(timeout), strict_response=True)
        except TimeoutError as exc:
            raise subprocess.TimeoutExpired(self.cmd, timeout) from exc
        except (EOFError, OSError, ValueError) as exc:
            rc = self._wait_exit_code(2.0)
            return {
                "ok": False,
                "exit_code": rc or 1,
                "stderr": f"worker 在操作 ({op_name}) 期间回执中断: {exc} (exit={rc})\n{self.stderr_tail()}",
                "request_sent": True,
                "next_action": "reconcile",
                "session_dead": True,
            }

    def generate_video(self, payload: dict[str, Any], timeout: float = 900.0) -> dict[str, Any]:
        """发送单条 generate_video JSONL 请求并阻塞等待响应（严禁自动重试）。"""
        return self._send_op("generate_video", payload, timeout=timeout)

    def upscale_video(self, payload: dict[str, Any], timeout: float = 900.0) -> dict[str, Any]:
        """发送单条 upscale_video JSONL 请求并阻塞等待响应（严禁自动重试）。"""
        return self._send_op("upscale_video", payload, timeout=timeout)

    def create_character(self, payload: dict[str, Any], timeout: float = 180.0) -> dict[str, Any]:
        return self._send_op("create_character", payload, timeout=timeout)

    def close(self, force_stop: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self.proc
        if proc is None:
            return
        try:
            if force_stop and proc.poll() is None:
                _terminate_popen_safely(proc, timeout_sec=6.0)
            elif proc.poll() is None and proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                    proc.stdin.flush()
                with contextlib.suppress(Exception):
                    proc.stdin.close()
                with contextlib.suppress(Exception):
                    self._read_json_line(5.0)
            if proc.poll() is None:
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    _terminate_popen_safely(proc, timeout_sec=8.0)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(Exception):
                        stream.close()
            self.proc = None

    def __enter__(self) -> "VideoWarmSessionClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class VideoDaemonSessionClient:
    """跨波常驻 TCP JSONL 视频热会话客户端（默认 close() 不关闭 Chrome）。"""

    def __init__(
        self,
        *,
        state_path: Path,
        host: str,
        port: int,
        token: str,
        pid: int = 0,
        jobs_run: int = 0,
        already_running: bool = False,
        mock_ipc: bool = False,
        profile: str = "",
        chrome_launch_id: str = "",
        proc: subprocess.Popen[Any] | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.chrome_launch_id = chrome_launch_id
        raw_host = str(host or "127.0.0.1").strip() or "127.0.0.1"
        norm_host = _normalize_loopback_host(raw_host)
        if norm_host is None:
            raise ValueError(f"VideoDaemonSessionClient 仅允许连接本机环回地址，拒绝 host={raw_host!r}")
        self.host = norm_host
        self.port = int(port)
        self.token = str(token)
        self.pid = int(pid or 0)
        self.jobs_run = int(jobs_run or 0)
        self.already_running = bool(already_running)
        self.is_first_session = not self.already_running
        self.mock_ipc = bool(mock_ipc)
        self.profile = str(profile or "").strip()
        self.is_daemon = True
        self.calls_sent = 0
        self._closed = False
        self._proc = proc

    @classmethod
    def connect_or_start(
        cls,
        python_exe: str | Path | None,
        worker_script: str | Path | None,
        *,
        profile: str = "",
        browser_engine: str = "auto",
        state_path: Path | None = None,
        idle_timeout_sec: float = DAEMON_IDLE_TIMEOUT,
        out_dir: str | Path = ".",
        mock_ipc: bool = False,
        startup_timeout: float = 120.0,
        page_max_mints: int = DAEMON_PAGE_MAX_MINTS,
        page_max_age_sec: float = DAEMON_PAGE_MAX_AGE,
        governor: TrafficGovernor | None = None,
        policy: TrafficPolicy | None = None,
        operation: str = "generate_video",
    ) -> "VideoDaemonSessionClient":
        governor = governor or TrafficGovernor()
        eff_profile = str(profile or "").strip() or _current_default_profile()
        resolved_state = state_path or _resolve_daemon_state_path(eff_profile, governor=governor)
        if not mock_ipc and (blocked := governor.network_block()) is not None:
            raise VideoWarmSessionStartupError(blocked[1], exit_code=blocked[0])
        existing = probe_video_daemon(resolved_state, profile=eff_profile, engine=browser_engine, mock_ipc=mock_ipc, governor=governor)
        if existing:
            _require_daemon_capability(existing, operation)
            return cls(
                state_path=resolved_state,
                host=str(existing["host"]),
                port=int(existing["port"]),
                token=str(existing["token"]),
                pid=int(existing.get("pid") or 0),
                jobs_run=int(existing.get("jobs_run") or 0),
                already_running=True,
                chrome_launch_id=str(existing.get("chrome_launch_id") or ""),
                mock_ipc=bool(existing.get("mock_ipc", mock_ipc)),
                profile=str(existing.get("profile") or eff_profile or ""),
            )
        if not python_exe or not worker_script or not worker_script.is_file():
            raise VideoWarmSessionStartupError(
                "未找到可用的 Python / flow_video_worker.py 以启动常驻视频 daemon",
                exit_code=EXIT_HARD_BLOCK,
            )
        proc, started = _start_video_daemon_with_proc(
            python_exe,
            worker_script,
            profile=eff_profile,
            engine=browser_engine,
            state_path=resolved_state,
            idle_timeout_sec=idle_timeout_sec,
            mock_ipc=mock_ipc,
            startup_timeout=startup_timeout,
            out_dir=out_dir,
            page_max_mints=page_max_mints,
            page_max_age_sec=page_max_age_sec,
            governor=governor,
            policy=policy,
        )
        _require_daemon_capability(started, operation)
        return cls(
            state_path=resolved_state,
            host=str(started["host"]),
            port=int(started["port"]),
            token=str(started["token"]),
            pid=int(started.get("pid") or 0),
            jobs_run=int(started.get("jobs_run") or 0),
            already_running=bool(started.get("already_running", False)),
            chrome_launch_id=str(started.get("chrome_launch_id") or ""),
            mock_ipc=bool(started.get("mock_ipc", mock_ipc)),
            profile=str(started.get("profile") or eff_profile or ""),
            proc=proc,
        )

    def _send_rpc_op(self, op_name: str, payload: dict[str, Any], timeout: float = 900.0) -> dict[str, Any]:
        """向常驻 daemon 发送单条 RPC 并等待响应（严禁自动重试）。"""
        if self._closed:
            raise RuntimeError("VideoDaemonSessionClient is closed")
        norm_host = _normalize_loopback_host(self.host)
        if norm_host is None:
            raise ValueError(f"VideoDaemonSessionClient 拒绝连接非本机环回地址: {self.host!r}")
        req = {"op": op_name, **payload}
        req_timeout = max(5.0, float(timeout))
        payload_bytes = (json.dumps({**req, "token": self.token}, ensure_ascii=False) + "\n").encode("utf-8")
        sent: bool | None = False
        try:
            with socket.create_connection((norm_host, self.port), timeout=req_timeout) as sock:
                sock.settimeout(req_timeout)
                sent = None  # sendall 出错时无法确定对端已收到多少数据。
                sock.sendall(payload_bytes)
                sent = True
                self.calls_sent += 1
                with sock.makefile("r", encoding="utf-8", errors="replace") as reader:
                    raw = reader.readline()
        except (socket.timeout, TimeoutError) as exc:
            raise subprocess.TimeoutExpired(["flow_video_worker.py", "--serve-tcp"], timeout) from exc
        except OSError as exc:
            return {
                "ok": False,
                "exit_code": 15,
                "stderr": f"daemon TCP 通信失败: {exc}",
                "request_sent": sent,
                "next_action": "reconcile" if sent is not False else None,
                "session_dead": True,
            }

        if not raw:
            return {
                "ok": False,
                "exit_code": 15,
                "stderr": f"daemon 在操作 ({op_name}) 期间断开连接 (EOF)",
                "request_sent": True,
                "session_dead": True,
            }
        try:
            res = json.loads(raw.strip())
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "exit_code": 15,
                "stderr": f"daemon 返回非法 JSON: {exc}",
                "request_sent": True,
                "session_dead": True,
            }
        if not isinstance(res, dict):
            return {
                "ok": False,
                "exit_code": 15,
                "stderr": f"daemon 返回非对象响应: {type(res).__name__}",
                "request_sent": True,
                "session_dead": True,
            }
        if res.get("daemon_jobs_run") is not None:
            self.jobs_run = int(res["daemon_jobs_run"])
        elif res.get("request_sent", True):
            self.jobs_run += 1
        return res

    def generate_video(self, payload: dict[str, Any], timeout: float = 900.0) -> dict[str, Any]:
        """向常驻 daemon 发送单条 generate_video RPC 并等待响应（严禁自动重试）。"""
        return self._send_rpc_op("generate_video", payload, timeout=timeout)

    def upscale_video(self, payload: dict[str, Any], timeout: float = 900.0) -> dict[str, Any]:
        """向常驻 daemon 发送单条 upscale_video RPC 并等待响应（严禁自动重试）。"""
        return self._send_rpc_op("upscale_video", payload, timeout=timeout)

    def generate(self, payload: dict[str, Any], timeout: float = 420.0) -> dict[str, Any]:
        return self._send_rpc_op("generate_image", payload, timeout=timeout)

    def upscale_image(self, payload: dict[str, Any], timeout: float = 420.0) -> dict[str, Any]:
        return self._send_rpc_op("upscale_image", payload, timeout=timeout)

    def create_character(self, payload: dict[str, Any], timeout: float = 180.0) -> dict[str, Any]:
        return self._send_rpc_op("create_character", payload, timeout=timeout)

    def close(self, force_stop: bool = False) -> dict[str, Any] | None:
        if self._closed and not force_stop:
            return None
        self._closed = True
        if force_stop:
            return stop_video_daemon(
                self.state_path,
                proc=self._proc,
                expected_pid=self.pid,
                expected_token=self.token,
                expected_launch_id=self.chrome_launch_id,
            )
        return None

    def __enter__(self) -> "VideoDaemonSessionClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(force_stop=False)


_VIDEO_VALUE_FLAGS = frozenset({
    "-i", "--initial-frame",
    "-e", "--end-frame",
    "--ref",
    "--reference-entity",
    "--reference-entity-name",
    "--aspect",
    "--model",
    "--duration",
    "--count", "-n",
    "--max-credits",
    "--out-file",
    "--project",
    "--project-name", "--project-title",
    "--resolution",
    "--ui-mode",
    "--profile",
    "--browser-visibility",
    "--transport",
    "--image",
    "--body-image",
})


def _normalize_video_cli_tokens(argv: list[Any]) -> list[str]:
    """统一将 `--opt=val` / `-i=val` 形式的视频 CLI 参数拆分为 `['--opt', 'val']`，确保预检、暂存与 IPC 完全同构。"""
    norm: list[str] = []
    after_double_dash = False
    for raw in (argv or []):
        tok = str(raw)
        if after_double_dash:
            norm.append(tok)
            continue
        stripped = tok.strip()
        if stripped == "--":
            after_double_dash = True
            norm.append(tok)
            continue
        if "=" in stripped and stripped.startswith("-"):
            opt_part, val_part = stripped.split("=", 1)
            if opt_part in _VIDEO_VALUE_FLAGS:
                norm.append(opt_part)
                norm.append(val_part)
                continue
        norm.append(tok)
    return norm


def _parse_video_cli_args(argv: list[Any]) -> dict[str, Any]:
    """共享视频 CLI 参数解析器：同时支持 `--opt val` 与 `--opt=val`，供预检、哈希提取与 IPC 载荷转换共用。"""
    tokens = _normalize_video_cli_tokens(argv)
    idx = 1 if (tokens and tokens[0] == "video") else 0
    mode = "t2v"
    if idx < len(tokens) and tokens[idx] in ("t2v", "i2v", "r2v"):
        mode = tokens[idx]
        idx += 1

    start_image: str | None = None
    end_image: str | None = None
    reference_images: list[str] = []
    reference_entities: list[str] = []
    reference_entity_names: list[str] = []
    aspect = "16:9"
    model: str | None = None
    duration: int | None = None
    count = 1
    max_credits: int | None = None
    output_file = ""
    project_id = ""
    project_name = ""
    resolution: str | None = None
    ui_mode: str | None = None
    profile: str = ""
    browser_visibility: str | None = None
    transport: str | None = None
    positionals: list[str] = []

    after_double_dash = False
    while idx < len(tokens):
        tok = tokens[idx]
        if after_double_dash:
            positionals.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            idx += 1
            continue
        if tok in ("-i", "--initial-frame") and idx + 1 < len(tokens):
            start_image = tokens[idx + 1].strip() or None
            idx += 2
        elif tok in ("-e", "--end-frame") and idx + 1 < len(tokens):
            end_image = tokens[idx + 1].strip() or None
            idx += 2
        elif tok == "--ref" and idx + 1 < len(tokens):
            val_r = tokens[idx + 1].strip()
            if val_r:
                reference_images.append(val_r)
            idx += 2
        elif tok == "--reference-entity" and idx + 1 < len(tokens):
            val_e = tokens[idx + 1].strip()
            if val_e:
                reference_entities.append(val_e)
            idx += 2
        elif tok == "--reference-entity-name" and idx + 1 < len(tokens):
            reference_entity_names.append(str(tokens[idx + 1] or "").strip())
            idx += 2
        elif tok == "--aspect" and idx + 1 < len(tokens):
            aspect = tokens[idx + 1].strip() or "16:9"
            idx += 2
        elif tok == "--model" and idx + 1 < len(tokens):
            model = tokens[idx + 1].strip() or None
            idx += 2
        elif tok == "--duration" and idx + 1 < len(tokens):
            raw_d = str(tokens[idx + 1]).strip()
            if raw_d:
                duration = int(float(raw_d))
            idx += 2
        elif tok in ("--count", "-n") and idx + 1 < len(tokens):
            raw_c = str(tokens[idx + 1]).strip()
            if raw_c:
                count = int(raw_c)
            idx += 2
        elif tok == "--max-credits" and idx + 1 < len(tokens):
            raw_mc = str(tokens[idx + 1]).strip()
            if raw_mc:
                max_credits = int(float(raw_mc))
            idx += 2
        elif tok == "--out-file" and idx + 1 < len(tokens):
            output_file = tokens[idx + 1].strip()
            idx += 2
        elif tok == "--project" and idx + 1 < len(tokens):
            project_id = tokens[idx + 1].strip()
            idx += 2
        elif tok in ("--project-name", "--project-title") and idx + 1 < len(tokens):
            project_name = tokens[idx + 1].strip()
            idx += 2
        elif tok == "--resolution" and idx + 1 < len(tokens):
            resolution = tokens[idx + 1].strip() or None
            idx += 2
        elif tok == "--ui-mode" and idx + 1 < len(tokens):
            ui_mode = tokens[idx + 1].strip() or None
            idx += 2
        elif tok == "--profile" and idx + 1 < len(tokens):
            profile = str(tokens[idx + 1] or "").strip()
            idx += 2
        elif tok == "--browser-visibility" and idx + 1 < len(tokens):
            browser_visibility = tokens[idx + 1].strip() or None
            idx += 2
        elif tok == "--transport" and idx + 1 < len(tokens):
            transport = tokens[idx + 1].strip() or None
            idx += 2
        elif tok == "--json":
            idx += 1
        else:
            positionals.append(tok)
            idx += 1

    while reference_entity_names and not reference_entity_names[-1]:
        reference_entity_names.pop()
    return {
        "mode": mode,
        "prompt": positionals[0] if positionals else "",
        "positionals": positionals,
        "start_image": start_image,
        "end_image": end_image,
        "reference_images": reference_images,
        "reference_entities": reference_entities,
        "reference_entity_names": reference_entity_names,
        "aspect": aspect,
        "model": model,
        "duration": duration,
        "count": count,
        "max_credits": max_credits,
        "output_file": output_file,
        "project_id": project_id,
        "project_name": project_name,
        "resolution": resolution,
        "ui_mode": ui_mode,
        "profile": profile,
        "browser_visibility": browser_visibility,
        "transport": transport,
    }


def _insert_before_double_dash(argv: list[str], extra_opts: list[str]) -> list[str]:
    """在首个 `--` 选项结束符之前插入新选项（无 `--` 时追加末尾），防止将选项误插进位置参数区。"""
    if not extra_opts:
        return list(argv)
    for idx, tok in enumerate(argv):
        if str(tok).strip() == "--":
            return [*argv[:idx], *extra_opts, *argv[idx:]]
    return [*argv, *extra_opts]


def _headed_video_args(args: list[str]) -> list[str]:
    result: list[str] = []
    tokens = _normalize_video_cli_tokens(args)
    skip = False
    after_double_dash = False
    for token in tokens:
        if after_double_dash:
            result.append(token)
            continue
        if skip:
            skip = False
            continue
        if token.strip() == "--":
            after_double_dash = True
            result.append(token)
            continue
        if token in ("--browser-visibility", "--transport"):
            skip = True
        else:
            result.append(token)
    return _insert_before_double_dash(result, ["--browser-visibility", "headed"])


def _gflow_args_to_video_worker_payload(
    job_id: str,
    staged_args: list[str],
    out_dir: str | Path,
    timeout_s: float = 900.0,
    check_health: bool = False,
) -> dict[str, Any]:
    """将脱敏后的 gflow video CLI 参数无损解析为 flow_video_worker JSONL 载荷。"""
    parsed = _parse_video_cli_args(staged_args)
    start_image = parsed["start_image"]
    end_image = parsed["end_image"]
    reference_images = parsed["reference_images"]
    upload_tokens, invalid_uuid_refs = classify_video_media_inputs(start_image, end_image, reference_images)
    if invalid_uuid_refs:
        raise ValueError(
            f"视频 reference_images (--ref) 仅支持本地文件路径，不支持站内媒体 UUID: {invalid_uuid_refs}"
        )
    payload: dict[str, Any] = {
        "job_id": str(job_id),
        "mode": parsed["mode"],
        "prompt": parsed["prompt"],
        "aspect": parsed["aspect"],
        "model": parsed["model"],
        "duration": parsed["duration"],
        "count": parsed["count"],
        "max_credits": parsed["max_credits"],
        "start_image": start_image,
        "end_image": end_image,
        "reference_images": reference_images,
        "reference_entities": parsed["reference_entities"],
        "reference_entity_names": parsed["reference_entity_names"],
        "output_file": parsed["output_file"],
        "out_dir": str(out_dir),
        "project_id": parsed["project_id"],
        "project_name": parsed["project_name"],
        "poll_timeout_s": float(timeout_s),
        "check_health": bool(check_health),
        "upload_tokens": upload_tokens,
    }
    if parsed["resolution"] is not None:
        norm_model = str(parsed.get("model") or "").strip().lower().replace("_", "-")
        norm_res = str(parsed["resolution"]).strip().lower()
        if norm_model in ("veo-lite", "veo-lite-lp", "veo-3-1-lite", "veo-3-1-lite-lp") and norm_res == "720p":
            print(
                f"[{job_id}] [Flow参数防呆] {parsed.get('model')} 原生输出即 720p 且面板无分辨率单选框，已自动省略 --resolution 720p",
                file=sys.stderr,
                flush=True,
            )
        else:
            payload["resolution"] = parsed["resolution"]
    if parsed["ui_mode"] is not None:
        payload["ui_mode"] = parsed["ui_mode"]
    if parsed["profile"]:
        payload["profile"] = parsed["profile"]
    return payload


@contextlib.contextmanager
def _stage_neutral_ref_args(
    argv: list[str],
    *,
    cache_dir: Path | None = None,
    stem_prefix: str = "",
    upload_records: list[dict[str, Any]] | None = None,
):
    """
    将 argv 中 -i / -e / --ref / --image / --body-image（兼容分隔与等号形式）指向的本地图片统一映射为纯 ASCII 中性文件名，
    避免将含中文或真实历史人名的路径暴露给 gflow：
    - 传入 cache_dir 时：落盘至工作区确定性缓存目录 neutral_refs_cache/<sha256_12>_<neutral_stem>.png（幂等复用，退出不删）；
    - 未传 cache_dir 时：兼容回退至临时目录，退出上下文自动清理。
    """
    out_args = _normalize_video_cli_tokens(argv)
    ref_flags = {"-i", "--initial-frame", "-e", "--end-frame", "--ref", "--image", "--body-image"}

    def _kind_and_stem(flag: str) -> tuple[str, str]:
        if flag in ("-i", "--initial-frame"):
            return "start", "start"
        if flag in ("-e", "--end-frame"):
            return "end", "end"
        if flag == "--image":
            return "character_portrait", f"char_{stem_prefix}_face" if stem_prefix else "char_face"
        if flag == "--body-image":
            return "character_body", f"char_{stem_prefix}_body" if stem_prefix else "char_body"
        return "ref", "ref"

    if cache_dir is not None:
        staged_map: dict[tuple[str, str], tuple[str, str, str, str]] = {}
        idx = 0
        while idx < len(out_args):
            flag = str(out_args[idx]).strip()
            if flag == "--":
                break
            if flag in ref_flags and idx + 1 < len(out_args):
                raw_val = str(out_args[idx + 1] or "").strip()
                if raw_val:
                    src_path = Path(raw_val)
                    if src_path.is_file():
                        kind, stem = _kind_and_stem(flag)
                        cache_key = (str(src_path.resolve()), stem)
                        if cache_key not in staged_map:
                            dst_path, digest = stage_neutral_ref_file(src_path, Path(cache_dir), neutral_stem=stem)
                            staged_map[cache_key] = (str(dst_path), digest, dst_path.name, kind)
                            if upload_records is not None:
                                upload_records.append({
                                    "sha256": digest,
                                    "cache_path": str(dst_path),
                                    "cache_filename": dst_path.name,
                                    "source_path": str(src_path.resolve()),
                                    "kind": kind,
                                })
                        out_args[idx + 1] = staged_map[cache_key][0]
                idx += 2
                continue
            if flag in _VIDEO_VALUE_FLAGS and idx + 1 < len(out_args):
                idx += 2
                continue
            idx += 1
        yield out_args
        return

    staged_tmp: dict[str, str] = {}
    tmp_ctx = tempfile.TemporaryDirectory(prefix="flow_neutral_refs_")
    try:
        tmp_dir = Path(tmp_ctx.name)
        idx_counter = 0
        idx = 0
        while idx < len(out_args):
            flag = str(out_args[idx]).strip()
            if flag == "--":
                break
            if flag in ref_flags and idx + 1 < len(out_args):
                raw_val = str(out_args[idx + 1] or "").strip()
                if raw_val:
                    src_path = Path(raw_val)
                    if src_path.is_file():
                        cache_key = str(src_path.resolve())
                        if cache_key not in staged_tmp:
                            idx_counter += 1
                            _, role_tag = _kind_and_stem(flag)
                            dst_path, _ = stage_neutral_ref_file(
                                src_path, tmp_dir, neutral_stem=f"ref_{idx_counter:02d}_{role_tag}",
                            )
                            staged_tmp[cache_key] = str(dst_path)
                        out_args[idx + 1] = staged_tmp[cache_key]
                idx += 2
                continue
            if flag in _VIDEO_VALUE_FLAGS and idx + 1 < len(out_args):
                idx += 2
                continue
            idx += 1
        yield out_args
    finally:
        tmp_ctx.cleanup()


def _extract_cli_profile(args: list[str]) -> str:
    return _extract_flag_value(args, "--profile")


def _run_gflow(
    gflow_bin: str,
    args: list[str],
    timeout: int = 900,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    real = _is_real_gflow_binary(gflow_bin)
    needs_network_isolation = real and args != ["--version"] and args[:2] != ["auth", "list"]
    eff_profile = (_extract_cli_profile(args) or _current_default_profile()) if needs_network_isolation else ""
    try:
        env = flow_subprocess_env(
            extra_env,
            profile=eff_profile,
            verify_egress=needs_network_isolation,
        )
    except AccountIsolationError as exc:
        return subprocess.CompletedProcess(args, EXIT_HARD_BLOCK, "", str(exc))
    try:
        cmd = gflow_subprocess_args(
            gflow_bin, args, _resolve_gflow_venv_python(gflow_bin) if real else None, real=real,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(args, 11, "", str(exc))
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
    )


def _format_stdio_tails(
    stdout: str | None,
    stderr: str | None,
    *,
    stdout_chars: int = 600,
    stderr_chars: int = 400,
) -> str:
    """格式化非空 stdout/stderr 尾部，避免 stderr 更新提示吞掉 --json 报错详情。"""
    parts: list[str] = []
    out_tail = (stdout or "").strip()[-stdout_chars:]
    err_tail = (stderr or "").strip()[-stderr_chars:]
    if out_tail:
        parts.append(f"[stdout] {out_tail}")
    if err_tail:
        parts.append(f"[stderr] {err_tail}")
    return "\n".join(parts)


def _is_structlog_event_dict(obj: Any) -> bool:
    """判断是否为 structlog 日志/告警单行 JSON（而非业务结果载荷）。"""
    if not isinstance(obj, dict):
        return False
    if not isinstance(obj.get("event"), str):
        return False
    if any(k in obj for k in ("level", "logger", "timestamp")):
        return True
    biz_markers = {
        "status",
        "ok",
        "data",
        "result",
        "character",
        "characters",
        "entity_id",
        "character_id",
        "project",
        "projects",
        "media_id",
        "media",
        "video",
        "credits",
        "credits_used",
        "remaining",
        "remaining_credits",
        "balance",
        "available",
        "profiles",
        "accounts",
    }
    return not any(k in obj for k in biz_markers)


def _parse_json_stdout(stdout: str) -> Any:
    """
    使用 JSONDecoder.raw_decode 遍历提取 stdout 中全部顶层 JSON 对象/数组：
    - 彻底兼容前导/尾随非 JSON 日志文本、单行 structlog 告警 JSON 与多行 indent=2 业务结果混排；
    - 优先返回最后一个有效业务载荷 dict（跳过纯 structlog event 日志 dict）；
    - 若无业务 dict，兼容顶层 JSON 数组（如 auth list --json）。
    """
    txt = str(stdout or "").strip()
    if not txt:
        return None

    decoder = json.JSONDecoder()
    dicts: list[dict[str, Any]] = []
    lists: list[list[Any]] = []
    pos = 0
    n = len(txt)
    while pos < n:
        next_obj = txt.find("{", pos)
        next_arr = txt.find("[", pos)
        candidates = [i for i in (next_obj, next_arr) if i != -1]
        if not candidates:
            break
        start = min(candidates)
        try:
            val, end = decoder.raw_decode(txt, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(val, dict):
            dicts.append(val)
        elif isinstance(val, list):
            lists.append(val)
        pos = end

    biz_dicts = [d for d in dicts if not _is_structlog_event_dict(d)]
    if biz_dicts:
        return biz_dicts[-1]

    dict_lists = [lst for lst in lists if len(lst) == 0 or all(isinstance(x, dict) for x in lst)]
    if dict_lists:
        return dict_lists[-1]

    if lists:
        try:
            whole = json.loads(txt)
            if isinstance(whole, list):
                return whole
        except Exception:
            pass
    return None


def _to_float_or_none(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val.strip():
        try:
            return float(val.strip())
        except ValueError:
            return None
    return None


def _extract_credits_remaining(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    for k in ("credits", "remaining", "remaining_credits", "balance", "available"):
        val = _to_float_or_none(payload.get(k))
        if val is not None:
            return val
    for sub_k in ("data", "user", "wallet", "account", "result", "credits"):
        sub = payload.get(sub_k)
        if isinstance(sub, dict):
            r = _extract_credits_remaining(sub)
            if r is not None:
                return r
    return None


def _extract_project_id(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for sub_k in ("project", "data", "result"):
        sub = payload.get(sub_k)
        if isinstance(sub, dict):
            for k in ("project_id", "id"):
                val = str(sub.get(k) or "").strip()
                if val:
                    return val
            sub_proj = sub.get("project")
            if isinstance(sub_proj, dict):
                for k in ("project_id", "id"):
                    val = str(sub_proj.get(k) or "").strip()
                    if val:
                        return val
    for k in ("project_id", "id"):
        val = str(payload.get(k) or "").strip()
        if val:
            return val
    return ""


def _extract_character_entity_id(payload: Any) -> str:
    """兼容 character.entity_id / data.entity_id / result.entity_id 与顶层 entity_id / id。"""
    if not isinstance(payload, dict):
        return ""
    char_obj = payload.get("character")
    if isinstance(char_obj, dict):
        for k in ("entity_id", "character_id", "id"):
            val = str(char_obj.get(k) or "").strip()
            if val:
                return val
    for sub_k in ("data", "result"):
        sub = payload.get(sub_k)
        if isinstance(sub, dict):
            for k in ("entity_id", "character_id", "id"):
                val = str(sub.get(k) or "").strip()
                if val:
                    return val
            sub_char = sub.get("character")
            if isinstance(sub_char, dict):
                for k in ("entity_id", "character_id", "id"):
                    val = str(sub_char.get(k) or "").strip()
                    if val:
                        return val
    for k in ("entity_id", "character_id", "id"):
        val = str(payload.get(k) or "").strip()
        if val:
            return val
    return ""


def _extract_media_meta(payload: Any) -> tuple[str, str, float | None]:
    if not isinstance(payload, dict):
        return "", "", None
    media_id = str(payload.get("media_id") or payload.get("video_id") or payload.get("id") or "").strip()
    project_id = str(payload.get("project_id") or "").strip()
    c_val: float | None = None
    for ck in ("quoted_credits", "credits_used", "credits_spent", "cost_credits", "credits"):
        if ck in payload:
            c_val = _to_float_or_none(payload.get(ck))
            if c_val is not None:
                break

    if not project_id and isinstance(payload.get("project"), dict):
        project_id = _extract_project_id(payload)
    if c_val is None and isinstance(payload.get("usage"), dict):
        usage = payload["usage"]
        for ck in ("quoted_credits", "credits_used", "credits_spent", "cost_credits", "credits"):
            if ck in usage:
                c_val = _to_float_or_none(usage.get(ck))
                if c_val is not None:
                    break

    nested_dicts: list[dict[str, Any]] = []
    for list_key in ("media", "videos", "outputs", "items", "assets"):
        lst = payload.get(list_key)
        if isinstance(lst, list):
            for item in lst:
                if isinstance(item, dict):
                    nested_dicts.append(item)
                    break
    for dict_key in ("video", "media", "result", "data"):
        sub = payload.get(dict_key)
        if isinstance(sub, dict):
            nested_dicts.append(sub)

    for sub in nested_dicts:
        sub_mid, sub_pid, sub_c = _extract_media_meta(sub)
        if not media_id and sub_mid:
            media_id = sub_mid
        if not project_id and sub_pid:
            project_id = sub_pid
        if c_val is None and sub_c is not None:
            c_val = sub_c
        if media_id and project_id and c_val is not None:
            break
    return media_id, project_id, c_val


def _has_360p_resolution(argv: list[Any]) -> bool:
    res_val = str(_parse_video_cli_args(argv).get("resolution") or "").strip().lower()
    return res_val == "360p"


def _trip_video_rate_limit_breaker(
    gov: TrafficGovernor,
    policy: TrafficPolicy,
    msg: str,
    stdout_text: str,
    stderr_text: str,
) -> None:
    ra = parse_retry_after_sec(f"{stdout_text or ''}\n{stderr_text or ''}")
    if is_upload_rate_limit(stdout_text or "", stderr_text or ""):
        cd = gov.compute_rate_limit_cooldown(policy, is_upload=True, retry_after_sec=ra)
        cd = max(3600.0, float(cd)) + random.uniform(0.0, 120.0)
        gov.trip_upload_breaker(msg, cooldown_sec=cd)
    else:
        cd = gov.compute_rate_limit_cooldown(policy, is_upload=False, retry_after_sec=ra)
        gov.trip_breaker(msg, requires_manual_reset=False, cooldown_sec=cd)


def _make_policy(args: argparse.Namespace) -> TrafficPolicy:
    min_gap = float(getattr(args, "min_gap_sec", 35.0))
    raw_video_s2s = getattr(args, "video_s2s_gap_sec", None)
    video_s2s = (0.0 if min_gap <= 0.0 else 210.0) if raw_video_s2s is None else float(raw_video_s2s)
    raw_video_finish = getattr(args, "video_finish_floor_sec", None)
    video_finish = (0.0 if min_gap <= 0.0 else 75.0) if raw_video_finish is None else float(raw_video_finish)
    raw_heat_3h = getattr(args, "video_heat_rest_submits_3h", None)
    video_heat_3h = (0 if min_gap <= 0.0 else 12) if raw_heat_3h is None else max(0, int(raw_heat_3h))
    raw_heat_np = getattr(args, "video_new_project_heat_submits_90m", None)
    video_heat_np = (0 if min_gap <= 0.0 else 8) if raw_heat_np is None else max(0, int(raw_heat_np))
    return TrafficPolicy(
        min_gap_sec=min_gap,
        video_s2s_gap_sec=video_s2s,
        video_finish_floor_sec=video_finish,
        video_heat_rest_submits_3h=video_heat_3h,
        video_new_project_heat_submits_90m=video_heat_np,
        max_per_hour=int(getattr(args, "max_per_hour", DEFAULT_VIDEO_MAX_PER_HOUR)),
        max_per_day=int(getattr(args, "max_per_day", DEFAULT_VIDEO_MAX_PER_DAY)),
        max_session_credits=float(getattr(args, "max_session_credits", 120.0)),
        max_daily_credits=float(getattr(args, "max_daily_credits", 0.0)),
        min_remaining_credits=float(getattr(args, "min_remaining_credits", 100.0)),
        breaker_cooldown_sec=float(getattr(args, "breaker_cooldown_sec", 2100.0)),
        block_peak_hours=bool(getattr(args, "block_peak", False)),
        max_recaptcha_per_window=int(getattr(args, "max_recaptcha_10m", 8)),
        character_setup_cooldown_sec=float(getattr(args, "char_cooldown_sec", 900.0)),
        upscale_after_video_cooldown_sec=float(getattr(args, "upscale_post_video_cooldown", 600.0)),
        **_shared_policy_options(args),
    )


def _get_governor(args: argparse.Namespace, *, profile: str | None = None) -> TrafficGovernor:
    effective = _cli_or_default_profile(args) if profile is None else profile
    return TrafficGovernor(resolve_profile_ledger_path(effective, getattr(args, "ledger_path", "")), profile=effective)


def _load_state(state_path: Path) -> dict[str, Any]:
    raw = load_json_safe(state_path, default=None)
    if isinstance(raw, dict):
        raw.setdefault("segments", {})
        raw.setdefault("characters", {})
        return raw
    return {"version": 1, "flow_project_id": "", "characters": {}, "segments": {}}


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = iso_now()
    atomic_write_json(state_path, state)


def _refresh_dashboard(plan: dict[str, Any], state: dict[str, Any], gov: TrafficGovernor, policy: TrafficPolicy, progress_md: Path) -> None:
    md = render_progress_markdown(plan, state, gov.summarize(policy), str(Path(__file__).resolve()))
    atomic_write_text(progress_md, md)


def _parse_role_aliases(raw_values: list[str] | str | None) -> dict[str, str]:
    """解析 '杨惠敏=RoleScoutA,女童军同伴=RoleScoutB' 形式的角色中性代号映射。"""
    items: list[str] = []
    if isinstance(raw_values, str):
        items = [raw_values]
    elif isinstance(raw_values, list):
        items = [str(x) for x in raw_values]
    out: dict[str, str] = {}
    for raw in items:
        for chunk in raw.replace(";", ",").split(","):
            part = chunk.strip()
            if not part or "=" not in part:
                continue
            rk, nn = part.split("=", 1)
            rk_s, nn_s = rk.strip(), nn.strip()
            if rk_s and nn_s:
                out[rk_s] = nn_s
    return out


_GFLOW_VALUE_FLAGS = _VIDEO_VALUE_FLAGS | {"--name", "--title", "--thinking-level", "--out", "--scale"}


def _extract_flag_value(argv: list[str], flag: str) -> str:
    found = ""
    options = iter(argv)
    for raw in options:
        token = str(raw).strip()
        if token == "--":
            break
        name, equals, value = token.partition("=")
        if name != flag and name not in _GFLOW_VALUE_FLAGS:
            continue
        if not equals:
            value = str(next(options, "")).strip()
            if value == "--":
                break
        if name == flag:
            found = value.strip()
    return found


def _replace_project_in_args(argv: list[str], target_pid: str) -> list[str]:
    if not target_pid:
        return list(argv)
    norm_argv = _normalize_video_cli_tokens(argv)
    cleaned: list[str] = []
    prof_idx: int | None = None
    after_double_dash = False
    i = 0
    while i < len(norm_argv):
        tok = str(norm_argv[i]).strip()
        if after_double_dash:
            cleaned.append(norm_argv[i])
            i += 1
            continue
        if tok == "--":
            after_double_dash = True
            cleaned.append(norm_argv[i])
            i += 1
            continue
        if tok in ("--project", "--project-name", "--project-title") and i + 1 < len(norm_argv):
            i += 2
            continue
        if tok == "--profile" and prof_idx is None:
            prof_idx = len(cleaned)
        if tok in _VIDEO_VALUE_FLAGS and i + 1 < len(norm_argv):
            cleaned.append(norm_argv[i])
            cleaned.append(norm_argv[i + 1])
            i += 2
            continue
        cleaned.append(norm_argv[i])
        i += 1
    if prof_idx is not None:
        cleaned[prof_idx:prof_idx] = ["--project", target_pid]
        return cleaned
    return _insert_before_double_dash(cleaned, ["--project", target_pid])


def _rebind_job_in_place(
    job: dict[str, Any],
    *,
    target_pid: str,
    project_chars: dict[str, dict[str, Any]],
    use_characters: bool = True,
) -> dict[str, Any]:
    """
    非破坏性原地重绑单条 job：
    - 100% 保留定制 prompt、model_alias、duration_sec、native_speech、audio_strategy、wave_id 等字段；
    - 仅更新 --project 与（对 r2v）将命中的本地角色肖像 --ref 替换为成对 --reference-entity / --reference-entity-name。
    """
    orig_args = list(job.get("gflow_args") or [])
    if len(orig_args) < 3:
        return {"changed": False, "segment_id": job.get("segment_id"), "warnings": ["gflow_args 格式异常，已跳过"]}

    new_args = _replace_project_in_args(orig_args, target_pid)
    warns: list[str] = []
    dropped_refs: list[str] = []
    bound_entities: list[dict[str, str]] = []

    if target_pid:
        job["project_id"] = target_pid

    if job.get("subcmd") == "r2v" and use_characters and project_chars:
        prefix = new_args[:3]  # ["video", "r2v", prompt]
        prompt_text = str(prefix[2] or "")
        if "@" in prompt_text:
            warns.append(f"{job.get('segment_id')}: prompt 中检测到 '@'，建议保持纯中性外貌描述避免触发实体异常")

        rest = new_args[3:]
        local_refs: list[str] = []
        tail_opts: list[str] = []
        i = 0
        while i < len(rest):
            tok = str(rest[i]).strip()
            if tok == "--ref" and i + 1 < len(rest):
                local_refs.append(str(rest[i + 1]))
                i += 2
                continue
            if tok in ("--reference-entity", "--reference-entity-name") and i + 1 < len(rest):
                i += 2
                continue
            tail_opts.append(rest[i])
            i += 1

        prev_role_keys = {
            str(e.get("role_key") or "").strip()
            for e in (job.get("character_entities") or [])
            if isinstance(e, dict) and str(e.get("role_key") or "").strip()
        }
        input_hashes = {
            str(Path(k).resolve()).lower(): str(v).lower()
            for k, v in (job.get("input_hashes") or {}).items()
            if k and v
        }
        ref_meta: list[tuple[str, str, str]] = []
        for rp in local_refs:
            rp_norm = str(Path(rp).resolve()).lower() if Path(rp).exists() else str(rp).replace("/", "\\").lower()
            h = input_hashes.get(rp_norm, "")
            if not h and Path(rp).is_file():
                h = sha256_file_hex(Path(rp)).lower()
            ref_meta.append((rp, rp_norm, h))

        drop_paths: set[str] = set()
        drop_hashes: set[str] = set()
        for role_k in sorted(project_chars.keys()):
            cinfo = project_chars[role_k]
            if not isinstance(cinfo, dict):
                continue
            eid = str(cinfo.get("entity_id") or "").strip()
            nn = str(cinfo.get("neutral_name") or "").strip()
            if not eid or not nn:
                continue
            ok_nn, reason_nn = is_valid_neutral_character_name(nn)
            if not ok_nn:
                warns.append(f"{job.get('segment_id')}: 跳过不合规角色卡 {role_k}({nn}): {reason_nn}")
                continue
            cpaths = {
                str(Path(x).resolve()).lower() if Path(x).exists() else str(x).replace("/", "\\").lower()
                for x in (
                    list(cinfo.get("local_files") or [])
                    + [cinfo.get("portrait_path") or "", cinfo.get("subject_path") or ""]
                )
                if str(x or "").strip()
            }
            chashes = {
                str(cinfo.get(hf) or "").strip().lower()
                for hf in ("portrait_sha256", "subject_sha256")
                if str(cinfo.get(hf) or "").strip()
            }
            hit = (role_k in prev_role_keys) or any(
                (rp_norm in cpaths) or (rh and rh in chashes)
                for _, rp_norm, rh in ref_meta
            )
            if hit:
                bound_entities.append({"id": eid, "name": nn, "role_key": role_k})
                drop_paths.update(cpaths)
                drop_hashes.update(chashes)

        if bound_entities:
            kept_refs: list[str] = []
            for rp, rp_norm, rh in ref_meta:
                if (rp_norm in drop_paths) or (rh and rh in drop_hashes):
                    dropped_refs.append(rp)
                else:
                    kept_refs.append(rp)
            if not kept_refs:
                warns.append(
                    f"{job.get('segment_id')}: 剔除角色图后本地 --ref 为空（gflow r2v 硬限 >=1），已保留原本地 --ref 未删减"
                )
                kept_refs = local_refs
                dropped_refs = []
                bound_entities = []
            else:
                max_refs = R2V_MAX_REFS.get(str(job.get("model_alias") or ""), 7)
                if max_refs > 0 and (len(kept_refs) + len(bound_entities) > max_refs):
                    warns.append(
                        f"{job.get('segment_id')}: 重绑后总槽位 {len(kept_refs) + len(bound_entities)} 超过上限 {max_refs}，已保持原状"
                    )
                    kept_refs = local_refs
                    dropped_refs = []
                    bound_entities = []

            rebuilt = list(prefix)
            for rp in kept_refs:
                rebuilt.extend(["--ref", rp])
            for ent in bound_entities:
                rebuilt.extend(["--reference-entity", ent["id"], "--reference-entity-name", ent["name"]])
            rebuilt.extend(tail_opts)
            new_args = rebuilt
            job["ref_count"] = len(kept_refs)
            job["character_entities"] = bound_entities

    changed = (new_args != orig_args) or bool(dropped_refs) or bool(bound_entities)
    job["gflow_args"] = new_args
    return {
        "changed": changed,
        "segment_id": job.get("segment_id"),
        "project_id": target_pid,
        "dropped_ref_count": len(dropped_refs),
        "character_entities": bound_entities,
        "warnings": warns,
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(args.gflow_bin)
    eff_profile = _cli_or_default_profile(args)
    governor = _get_governor(args, profile=eff_profile)
    state_path = _resolve_daemon_state_path(eff_profile, getattr(args, "daemon_state_file", ""), governor=governor)
    daemon_state = load_json_safe(state_path, default={}) or {}
    daemon_pid = int(daemon_state.get("pid") or 0)
    daemon_alive = daemon_pid > 0 and _is_pid_alive(daemon_pid)
    local = {"status": "pass" if gflow_bin else "fail"}
    binding = resolve_account_binding(eff_profile)
    report: dict[str, Any] = {
        "gflow_bin": gflow_bin,
        "profile": eff_profile,
        "account_isolation": binding.to_dict() if binding is not None else {"isolated": False, "profile": eff_profile},
        "global_dispatch_lock": inspect_global_dispatch_lock(resolve_global_dispatch_lock_path(_flow_lock_path(args, governor, profile=eff_profile))),
        "daemon": {"alive": daemon_alive, "pid": daemon_pid or None, "state_file": str(state_path)},
        "local": local,
        "traffic": governor.summarize(_make_policy(args)),
        "mcp_registered": "gflow" in ((load_json_safe(MCP_CONFIG_PATH, default={}) or {}).get("mcpServers") or {}),
    }
    if gflow_bin:
        version_result = _run_gflow(gflow_bin, ["--version"], timeout=30)
        profiles = _run_gflow(gflow_bin, ["auth", "list", "--json"], timeout=30)
        report["gflow_version"] = (version_result.stdout or version_result.stderr).strip()
        report["auth_list"] = _parse_json_stdout(profiles.stdout) if not profiles.returncode else None
        version = report["gflow_version"].split()[-1:]
        if version_result.returncode or profiles.returncode or not supported_gflow_version(next(iter(version), "")):
            local["status"] = "fail"
    report.update(run_doctor_checks(
        governor, gflow_bin, eff_profile, _run_gflow,
        online=bool(getattr(args, "online", False)), daemon_alive=daemon_alive,
    ))
    report["ok"] = local["status"] == "pass" and all(
        report[key]["status"] != "fail" for key in ("auth_status", "credits_probe")
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return EXIT_OK if report["ok"] else 1


def cmd_plan(args: argparse.Namespace) -> int:
    if args.batch_size > 5 and not args.allow_large_batch:
        print("错误：默认限制 --batch-size <= 5 以防止触碰流量顶端；确需放大请显式追加 --allow-large-batch。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    state_path = Path(paths["state_path"])
    with SingleFlightLock(state_path.with_suffix(".lock").resolve()):
        plan = build_flow_plan(
            project_root=Path(args.project_root),
            episode=args.episode,
            batch_size=args.batch_size,
            as_of_date=args.as_of_date,
            flow_tier=args.flow_tier,
            use_characters=args.use_characters,
            max_credits_override=args.max_credits_per_job,
            project_id=args.project_id,
            project_name=args.project_name,
            profile=args.profile,
            pass_veo_duration=getattr(args, "pass_veo_duration", False),
            omit_duration=getattr(args, "omit_duration", False),
        )
        gov = _get_governor(args)
        policy = _make_policy(args)
        state = _load_state(state_path)
        atomic_write_json(Path(paths["plan_path"]), plan)
        _refresh_dashboard(plan, state, gov, policy, Path(paths["progress_md_path"]))

    print(json.dumps({
        "ok": plan["ok"],
        "plan_path": str(paths["plan_path"]),
        "progress_md": str(paths["progress_md_path"]),
        "summary": plan.get("summary"),
        "waves": plan.get("waves"),
        "warnings": plan.get("warnings"),
        "errors": plan.get("errors"),
    }, ensure_ascii=False, indent=2))
    return EXIT_OK if plan["ok"] else EXIT_VALIDATION_ERROR


def cmd_status(args: argparse.Namespace) -> int:
    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    gov = _get_governor(args)
    policy = _make_policy(args)
    plan = load_json_safe(Path(paths["plan_path"]), default={}) or {}
    state = _load_state(Path(paths["state_path"]))
    index_path = Path(paths["project_index_path"])
    project_index = load_project_index(index_path, episode=str(paths["episode"]), project_root=str(paths["project_root"]))
    sync_index_from_state(project_index, state, plan=plan)
    seg_states = state.get("segments") or {}
    counts: dict[str, int] = {}
    for j in plan.get("jobs") or []:
        st = "SKIP_SEEDANCE" if not j.get("actionable") else (seg_states.get(j["segment_id"]) or {}).get("status", "PENDING")
        counts[st] = counts.get(st, 0) + 1
    if plan:
        _refresh_dashboard(plan, state, gov, policy, Path(paths["progress_md_path"]))
    print(json.dumps({
        "episode": str(paths["episode"]),
        "plan_exists": bool(plan),
        "project_index_exists": index_path.is_file(),
        "progress_md": str(paths["progress_md_path"]),
        "flow_project_id": project_index.get("active_project_id") or state.get("flow_project_id", ""),
        "characters_registered": len(state.get("characters") or {}),
        "project_index": summarize_project_index(project_index),
        "segment_counts": counts,
        "traffic": gov.summarize(policy),
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_sync_index(args: argparse.Namespace) -> int:
    """纯本地零联网：初始化或同步 flow_project_index.json（老项目片段归属 + 角色中性代号映射 + 50 段轮换阈值）。"""
    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    state_path = Path(paths["state_path"])
    index_path = Path(paths["project_index_path"])
    role_aliases = _parse_role_aliases(getattr(args, "role_alias", None))
    with SingleFlightLock(state_path.with_suffix(".lock").resolve()):
        plan = load_json_safe(Path(paths["plan_path"]), default={}) or {}
        state = _load_state(state_path)
        project_index = load_project_index(index_path, episode=str(paths["episode"]), project_root=str(paths["project_root"]))
        try:
            sync_index_from_state(
                project_index,
                state,
                plan=plan,
                role_aliases=role_aliases,
                rotate_every_segments=getattr(args, "rotate_every_segments", None),
            )
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return EXIT_VALIDATION_ERROR

        arch_pid = str(getattr(args, "archive_project", "") or "").strip()
        if arch_pid:
            ensure_project_entry(
                project_index,
                arch_pid,
                status="archived",
                note=str(getattr(args, "note", "") or ""),
            )
        elif getattr(args, "note", "") and project_index.get("active_project_id"):
            ensure_project_entry(
                project_index,
                str(project_index["active_project_id"]),
                note=str(args.note),
            )

        save_project_index(index_path, project_index)
    print(json.dumps({
        "ok": True,
        "project_index_path": str(index_path),
        "summary": summarize_project_index(project_index),
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_register_project(args: argparse.Namespace) -> int:
    """纯本地零联网：登记在网页端新建好的干净 Flow Project，支持自动归档老项目并激活新项目。"""
    pid = str(args.project_id or "").strip()
    if not pid:
        print("错误：必须通过 --project-id 提供已新建的 Flow Project ID", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    state_path = Path(paths["state_path"])
    index_path = Path(paths["project_index_path"])
    with SingleFlightLock(state_path.with_suffix(".lock").resolve()):
        plan = load_json_safe(Path(paths["plan_path"]), default={}) or {}
        state = _load_state(state_path)
        project_index = load_project_index(index_path, episode=str(paths["episode"]), project_root=str(paths["project_root"]))
        sync_index_from_state(project_index, state, plan=plan)

        activate = not bool(getattr(args, "no_activate", False))
        ensure_project_entry(
            project_index,
            pid,
            title=str(getattr(args, "title", "") or f"{Path(args.project_root).name}-{paths['episode']}"),
            status="active",
            activate=activate,
            archive_others=bool(getattr(args, "archive_previous", False)),
            note=str(getattr(args, "note", "") or ""),
        )
        save_project_index(index_path, project_index)
        if activate:
            state["flow_project_id"] = pid
            _save_state(state_path, state)

    print(json.dumps({
        "ok": True,
        "project_index_path": str(index_path),
        "registered_project_id": pid,
        "activated": activate,
        "summary": summarize_project_index(project_index),
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_rebind_plan(args: argparse.Namespace) -> int:
    """纯本地零联网：非破坏性原地更新未完成片段的 --project 与中性代号人物卡，严禁覆盖定制路由与提示词。"""
    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    plan_path = Path(paths["plan_path"])
    state_path = Path(paths["state_path"])
    index_path = Path(paths["project_index_path"])
    dry_run = bool(getattr(args, "dry_run", False))
    lock_ctx = (
        contextlib.nullcontext()
        if dry_run
        else SingleFlightLock(state_path.with_suffix(".lock").resolve())
    )
    with lock_ctx:
        if not plan_path.is_file():
            print(f"错误：未找到计划文件 {plan_path}", file=sys.stderr)
            return EXIT_VALIDATION_ERROR

        plan = load_json_safe(plan_path, default={}) or {}
        state = _load_state(state_path)
        project_index = load_project_index(index_path, episode=str(paths["episode"]), project_root=str(paths["project_root"]))
        sync_index_from_state(project_index, state, plan=plan)

        target_pid = (
            str(getattr(args, "project_id", "") or "").strip()
            or str(project_index.get("active_project_id") or "").strip()
            or str(state.get("flow_project_id") or "").strip()
        )
        if not target_pid:
            print("错误：未找到目标 project_id，请先 register-project 或传入 --project-id", file=sys.stderr)
            return EXIT_VALIDATION_ERROR

        use_chars = not bool(getattr(args, "no_use_characters", False))
        project_chars = get_project_characters(project_index, target_pid) if use_chars else {}
        seg_filter = {normalize_seg_id(s) for s in str(getattr(args, "segments", "") or "").split(",") if s.strip()}
        include_done = bool(getattr(args, "include_done", False))
        seg_states = state.get("segments") or {}

        updated_details: list[dict[str, Any]] = []
        all_warnings: list[str] = []
        total_dropped_refs = 0

        for j in plan.get("jobs") or []:
            if not j.get("actionable"):
                continue
            sid = str(j.get("segment_id") or "")
            if seg_filter and normalize_seg_id(sid) not in seg_filter:
                continue
            st = str((seg_states.get(sid) or {}).get("status") or "PENDING")
            if st in ("DONE", "UPSCALED") and not include_done:
                continue
            res = _rebind_job_in_place(
                j,
                target_pid=target_pid,
                project_chars=project_chars,
                use_characters=use_chars,
            )
            all_warnings.extend(res.get("warnings") or [])
            total_dropped_refs += int(res.get("dropped_ref_count") or 0)
            if res.get("changed"):
                updated_details.append(res)

        if not dry_run:
            backup_path = plan_path.parent / "flow_run_plan.backup_pre_rebind.json"
            if not backup_path.exists():
                shutil.copy2(str(plan_path), str(backup_path))
            atomic_write_json(plan_path, plan)
            gov = _get_governor(args)
            policy = _make_policy(args)
            _refresh_dashboard(plan, state, gov, policy, Path(paths["progress_md_path"]))

    print(json.dumps({
        "ok": True,
        "dry_run": dry_run,
        "target_project_id": target_pid,
        "available_neutral_characters": len(project_chars),
        "updated_segments_count": len(updated_details),
        "eliminated_duplicate_ref_uploads": total_dropped_refs,
        "warnings": all_warnings,
        "updated_segments": updated_details,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_reset_breaker(args: argparse.Namespace) -> int:
    profile = _cli_or_default_profile(args)
    gov = _get_governor(args, profile=profile)
    try:
        with SingleFlightLock(_flow_lock_path(args, gov, profile=profile)):
            gov.reset_breaker(force=bool(getattr(args, "force", False)))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_AUTH_OR_CAPTCHA
    print(json.dumps({"ok": True, "message": "Flow 熔断器已手动复位", "ledger": str(gov.ledger_path)}, ensure_ascii=False, indent=2))
    return EXIT_OK


def _probe_live_credits(
    gflow_bin: str, profile: str, policy: TrafficPolicy, needed_credits: float,
    governor: TrafficGovernor,
) -> tuple[bool, float | None, str, int]:
    if (blocked := governor.network_block()) is not None:
        return False, None, blocked[1], blocked[0]
    args = ["credits", "user", "--json"] + (["--profile", profile] if profile else [])
    try:
        result = _run_gflow(gflow_bin, args, timeout=60)
    except subprocess.TimeoutExpired:
        return False, None, "积分实时探测超时", EXIT_CREDIT_GUARD
    if result.returncode:
        cat, msg = classify_gflow_failure(result.returncode, result.stdout, result.stderr)
        waf = is_waf_failure(result.returncode, result.stdout, result.stderr)
        if waf:
            governor.trip_breaker(msg, requires_manual_reset=True, is_waf=True, policy=policy)
        return False, None, f"积分实时探测失败 ({cat}): {msg}", EXIT_AUTH_OR_CAPTCHA if waf else EXIT_CREDIT_GUARD
    rem = _extract_credits_remaining(business_json(result.stdout))
    if rem is None:
        return False, None, "积分载荷缺少可验证的 credits", EXIT_CREDIT_GUARD
    if rem < policy.min_remaining_credits or rem < needed_credits:
        return False, rem, f"账号剩余积分 {rem} 不满足保留底线或本波预算", EXIT_CREDIT_GUARD
    return True, rem, "OK", EXIT_OK


def cmd_setup_characters(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(getattr(args, "gflow_bin", ""))
    if _explicit_cold_block(args, gflow_bin):
        return EXIT_HARD_BLOCK


    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    manifest = load_json_safe(Path(paths["manifest_path"]), default={}) or {}
    plan_path = Path(paths["plan_path"])
    plan = load_json_safe(plan_path, default={}) or {}
    plan_digest = canonical_json_digest(plan)
    cards = manifest.get("flow_character_cards") or plan.get("flow_character_cards") or []
    if not cards:
        print(json.dumps({"ok": True, "message": "本集无 flow_character_cards，跳过角色建档"}, ensure_ascii=False))
        return EXIT_OK

    policy = _make_policy(args)
    state_path = Path(paths["state_path"])
    index_path = Path(paths["project_index_path"])
    cache_dir = Path(paths["neutral_refs_cache_dir"])
    log_path = Path(paths["log_path"])
    work_dir = Path(paths["work_dir"])
    ep = str(paths["episode"])

    role_aliases_cli = _parse_role_aliases(getattr(args, "role_alias", None))
    portrait_only = bool(getattr(args, "portrait_only", False))
    only_used_in_pending = bool(getattr(args, "only_used_in_pending", False))
    roles_filter = {
        s.strip() for s in str(getattr(args, "roles", "") or "").split(",") if s.strip()
    }

    # 若启用 --only-used-in-pending，仅筛选在未完成 r2v 片段中实际被引用的角色肖像
    pending_ref_paths: set[str] = set()
    pending_ref_hashes: set[str] = set()
    jobs = [j for j in plan.get("jobs") or [] if j.get("actionable", True)]
    if only_used_in_pending and plan:
        segments = _load_state(state_path)["segments"]
        jobs = [
            j for j in jobs if j.get("subcmd") == "r2v"
            and (segments.get(j.get("segment_id")) or {}).get("status") not in ("DONE", "UPSCALED")
        ]
    try:
        profile = _resolve_session_profile(str(args.profile or "").strip(), (_extract_job_profile(j) for j in jobs))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    gov = _get_governor(args, profile=profile)
    with flow_state_locks(_flow_lock_path(args, gov, profile=profile), state_path), contextlib.ExitStack() as sessions:
        try:
            latest_plan = load_json_safe(plan_path, default={}) or {}
        except (OSError, ValueError):
            latest_plan = None
        if not isinstance(latest_plan, dict) or canonical_json_digest(latest_plan) != plan_digest:
            print(
                f"检测到计划文件 {plan_path} 在获取状态锁前已变更，请重新运行 setup-characters。",
                file=sys.stderr,
            )
            return EXIT_VALIDATION_ERROR
        state = _load_state(state_path)
        if only_used_in_pending and plan:
            jobs = [j for j in jobs if (state["segments"].get(j.get("segment_id")) or {}).get("status")
                    not in ("DONE", "UPSCALED")]
            for j in jobs:
                jargs = list(j.get("gflow_args") or [])
                for idx_a in range(len(jargs) - 1):
                    if str(jargs[idx_a]).strip() == "--ref":
                        rp_s = str(jargs[idx_a + 1] or "").strip()
                        if rp_s:
                            pending_ref_paths.add(str(Path(rp_s).resolve()).lower() if Path(rp_s).exists() else rp_s.lower())
                for k_path, k_hash in (j.get("input_hashes") or {}).items():
                    if k_path:
                        pending_ref_paths.add(str(Path(k_path).resolve()).lower() if Path(k_path).exists() else str(k_path).lower())
                    if k_hash:
                        pending_ref_hashes.add(str(k_hash).lower())
        if (blocked := gov.network_block()) is not None:
            print(blocked[1], file=sys.stderr)
            return blocked[0]
        try:
            mode = _select_session_mode(args, gflow_bin, None, "create_character")
            daemon_info = _job_daemon_probe(args, gov, profile=profile) if mode != "cold" else None
            mode = _select_session_mode(args, gflow_bin, daemon_info, "create_character")
        except VideoWarmSessionStartupError as exc:
            print(exc, file=sys.stderr)
            return exc.exit_code
        worker = None
        title = args.project_name or f"{Path(args.project_root).name}-{ep}"

        project_index = load_project_index(index_path, episode=ep, project_root=str(paths["project_root"]))
        try:
            sync_index_from_state(project_index, state, plan=plan, role_aliases=role_aliases_cli)
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return EXIT_VALIDATION_ERROR

        pid = (
            str(args.project_id or "").strip()
            or str(project_index.get("active_project_id") or "").strip()
            or str(state.get("flow_project_id") or "").strip()
        )
        if not pid and mode == "cold":
            pargs = ["project", "create", "--title", title, "--json"] + (["--profile", profile] if profile else [])
            pres = _run_gflow(gflow_bin, pargs, timeout=60)
            if pres.returncode != 0:
                cat, msg = classify_gflow_failure(pres.returncode, pres.stdout, pres.stderr)
                if cat == "AUTH_OR_CAPTCHA":
                    gov.trip_breaker(msg, requires_manual_reset=True, is_waf=is_waf_failure(pres.returncode, pres.stdout, pres.stderr), policy=policy)
                    return EXIT_AUTH_OR_CAPTCHA
                detail_hint = _format_stdio_tails(pres.stdout, pres.stderr)
                print(f"创建 Flow Project 失败: {msg}" + (f"\n{detail_hint}" if detail_hint else ""), file=sys.stderr)
                return pres.returncode or 1
            pdata = _parse_json_stdout(pres.stdout)
            pid = _extract_project_id(pdata)
            if not pid:
                print(
                    f"错误：创建 Flow Project 后未能从输出解析有效 project_id，已停机\n"
                    f"stdout_tail={(pres.stdout or '')[-400:]}",
                    file=sys.stderr,
                )
                return 1
            ensure_project_entry(project_index, pid, title=title, status="active", activate=True)
            state["flow_project_id"] = pid
            _save_state(state_path, state)
            save_project_index(index_path, project_index)
        elif pid:
            ensure_project_entry(project_index, pid, title=str(args.project_name or ""), status="active")

        proj_chars = get_project_characters(project_index, pid)
        aliases = project_index.setdefault("neutral_role_aliases", {})
        used_neutral_names: set[str] = {
            str(c.get("neutral_name") or "").strip()
            for c in proj_chars.values()
            if isinstance(c, dict) and str(c.get("neutral_name") or "").strip()
        }

        created = 0
        skipped_unused: list[str] = []
        created_summary: list[dict[str, str]] = []
        for card in cards:
            role_id = str(card.get("role_id") or card.get("role_name") or "").strip()
            role_name = str(card.get("role_name") or role_id).strip()
            if not role_id:
                continue

            neutral_name = resolve_neutral_character_name(
                role_id,
                neutral_aliases=aliases,
                used_names=used_neutral_names - {aliases.get(role_id, "")},
            )
            ok_nn, reason_nn = is_valid_neutral_character_name(neutral_name)
            if not ok_nn:
                print(f"错误：角色 {role_id} 的中性代号 '{neutral_name}' 校验失败: {reason_nn}", file=sys.stderr)
                return EXIT_VALIDATION_ERROR
            aliases[role_id] = neutral_name

            if roles_filter and not ({role_id, role_name, neutral_name} & roles_filter):
                continue

            # 按 project_id 严格隔离查重（老项目实体绝不阻断新项目建中性卡）
            existing_proj_rec = proj_chars.get(role_id)
            if isinstance(existing_proj_rec, dict):
                existing_eid = str(existing_proj_rec.get("entity_id") or "").strip()
                if not existing_eid:
                    print(
                        f"错误：项目 {pid} 中角色 {role_id}({neutral_name}) 的 entity_id 为空，"
                        f"请先通过 `gflow character list --project {pid} --json` 核对后再继续。",
                        file=sys.stderr,
                    )
                    return EXIT_VALIDATION_ERROR
                used_neutral_names.add(str(existing_proj_rec.get("neutral_name") or neutral_name))
                continue

            # 兼容旧单项目 state 中同 project_id 的空 entity_id 拦截
            legacy_rec = state["characters"].get(role_id)
            if isinstance(legacy_rec, dict):
                legacy_pid = str(legacy_rec.get("project_id") or state.get("flow_project_id") or "")
                legacy_eid = str(legacy_rec.get("entity_id") or "").strip()
                if legacy_pid == pid and not legacy_eid:
                    print(
                        f"错误：本地 state 中角色 {role_name} 的 entity_id 为空（疑似旧版解析遗留），"
                        f"请先通过 `gflow character list --project {pid} --json` 核对并回填后再继续，已停机防重复建档。",
                        file=sys.stderr,
                    )
                    return EXIT_VALIDATION_ERROR

            portrait = resolve_asset_path(
                str(card.get("portrait_png") or card.get("fallback_png") or ""),
                Path(args.project_root),
                work_dir,
            )
            subject = (
                None
                if portrait_only
                else resolve_asset_path(str(card.get("subject_png") or ""), Path(args.project_root), work_dir)
            )
            if not portrait:
                print(f"错误：角色 {role_name} 缺少有效头肩肖像图，已停机", file=sys.stderr)
                return EXIT_VALIDATION_ERROR

            portrait_sha = sha256_file_hex(portrait)
            subject_sha = sha256_file_hex(subject) if subject else ""

            if only_used_in_pending and pending_ref_paths:
                cand_paths = {str(portrait.resolve()).lower()}
                cand_hashes = {portrait_sha.lower()}
                if subject:
                    cand_paths.add(str(subject.resolve()).lower())
                    cand_hashes.add(subject_sha.lower())
                if not (cand_paths & pending_ref_paths) and not (cand_hashes & pending_ref_hashes):
                    skipped_unused.append(f"{role_id}({neutral_name})")
                    continue

            ok, wait_s, reason, code = gov.check_pre_submit(0.0, 0.0, policy, action_type="character")
            if not ok:
                print(reason, file=sys.stderr)
                return code
            if wait_s > 0:
                time.sleep(wait_s)

            # 强制仅使用纯英文中性代号 --name，并对 --image / --body-image 走确定性脱敏缓存
            cargs = ["character", "create", "--project", pid, "--name", neutral_name, "--image", str(portrait)]
            if subject and str(subject) != str(portrait):
                cargs.extend(["--body-image", str(subject)])
            if profile:
                cargs.extend(["--profile", profile])
            cargs.append("--json")

            up_recs: list[dict[str, Any]] = []
            if mode != "cold" and worker is None:
                try:
                    worker = _start_job_session(
                        args, mode, gflow_bin, gov, policy, "create_character", work_dir,
                        profile=profile, warm_engine="playwright",
                    )
                except VideoWarmSessionStartupError as exc:
                    print(exc, file=sys.stderr)
                    return exc.exit_code
                sessions.enter_context(worker)
            telemetry = _session_telemetry(worker, mode)
            response: dict[str, Any] = {}
            with _stage_neutral_ref_args(
                cargs, cache_dir=cache_dir, stem_prefix=neutral_name, upload_records=up_recs,
            ) as staged_cargs:
                dispatch_lock_path = resolve_global_dispatch_lock_path(_flow_lock_path(args, gov, profile=profile))
                with GlobalDispatchLock(dispatch_lock_path, profile=profile, action="character", job_id=role_id):
                    if worker is None:
                        cres = _run_gflow(gflow_bin, staged_cargs, timeout=180)
                    else:
                        try:
                            response = worker.create_character({
                                "job_id": role_id, "project_id": pid, "project_name": title,
                                "name": neutral_name, "portrait": _extract_flag_value(staged_cargs, "--image"),
                                "body": _extract_flag_value(staged_cargs, "--body-image"),
                                "profile": profile, "timeout_s": 180,
                                "recent_waf_recovery": gov.summarize(policy)["recent_waf_recovery"],
                            })
                        except subprocess.TimeoutExpired:
                            response = {"ok": False, "exit_code": 124, "stderr": "Flow 建卡超时，结果待核对",
                                        "session_dead": True, "request_sent": None}
                        if response.get("session_dead"):
                            worker.close(force_stop=True)
                        cres = subprocess.CompletedProcess(
                            staged_cargs, int(response.get("exit_code") or (0 if response.get("ok") else 1)),
                            json.dumps(response), str(response.get("stderr") or ""),
                        )
                        if not pid and response.get("project_id"):
                            pid = str(response["project_id"])
                            ensure_project_entry(project_index, pid, title=title, status="active", activate=True)
                            state["flow_project_id"] = pid
                            _save_state(state_path, state)
                            save_project_index(index_path, project_index)
            traffic = {**telemetry, "request_sent": response.get("request_sent"),
                       "upload_tokens": int(response.get("upload_tokens") or 0)}
            if cres.returncode != 0:
                cat, msg = classify_gflow_failure(cres.returncode, cres.stdout, cres.stderr, response)
                waf = is_waf_failure(cres.returncode, cres.stdout, cres.stderr, response)
                gov.record_event("character", ep, role_id, 0.0, cat, cres.returncode, is_waf=waf, **traffic)
                if cat == "AUTH_OR_CAPTCHA":
                    gov.trip_breaker(msg, requires_manual_reset=True, is_waf=waf, policy=policy)
                    return EXIT_AUTH_OR_CAPTCHA
                if cat == "RATE_LIMIT_OR_QUOTA":
                    _trip_video_rate_limit_breaker(gov, policy, msg, cres.stdout, cres.stderr)
                    return EXIT_TRAFFIC_CAP
                detail_hint = _format_stdio_tails(cres.stdout, cres.stderr)
                print(f"角色 {role_id}({neutral_name}) 建档失败: {msg}" + (f"\n{detail_hint}" if detail_hint else ""), file=sys.stderr)
                return cres.returncode or 1

            cdata = _parse_json_stdout(cres.stdout)
            eid = _extract_character_entity_id(cdata)
            if not eid:
                gov.record_event("character", ep, role_id, 0.0, "PARSE_ERROR", 1, **traffic)
                append_jsonl(
                    log_path,
                    {
                        "event": "CHARACTER_PARSE_FAIL",
                        "role_id": role_id,
                        "neutral_name": neutral_name,
                        "project_id": pid,
                        "stdout_tail": (cres.stdout or "")[-800:],
                    },
                )
                print(
                    f"错误：角色 {role_id}({neutral_name}) 建档返回中未能解析有效 entity_id，拒绝静默写入空值并停机。\n"
                    f"stdout_tail={(cres.stdout or '')[-400:]}",
                    file=sys.stderr,
                )
                return 1

            local_files = [str(portrait)] + ([str(subject)] if subject else [])
            record_project_character(
                project_index,
                pid,
                role_key=role_id,
                neutral_name=neutral_name,
                entity_id=eid,
                portrait_path=str(portrait),
                portrait_sha256=portrait_sha,
                subject_path=str(subject) if subject else "",
                subject_sha256=subject_sha,
                local_files=local_files,
            )
            record_upload_entries(project_index, up_recs, project_id=pid, segment_id=f"char:{neutral_name}")
            save_project_index(index_path, project_index)

            state["flow_project_id"] = pid
            state["characters"][role_id] = {
                "entity_id": eid,
                "role_name": role_name,
                "neutral_name": neutral_name,
                "project_id": pid,
                "portrait_sha256": portrait_sha,
                "subject_sha256": subject_sha,
                "local_files": local_files,
                "created_at": iso_now(),
            }
            _save_state(state_path, state)
            gov.record_event("character", ep, role_id, 0.0, "OK", 0, **traffic)
            append_jsonl(
                log_path,
                {
                    "event": "CHARACTER_CREATED",
                    "project_id": pid,
                    "role_id": role_id,
                    "neutral_name": neutral_name,
                    "entity_id": eid,
                },
            )
            used_neutral_names.add(neutral_name)
            proj_chars = get_project_characters(project_index, pid)
            created_summary.append({"role_key": role_id, "neutral_name": neutral_name, "entity_id": eid})
            created += 1

        save_project_index(index_path, project_index)
        print(json.dumps({
            "ok": True,
            "flow_project_id": pid,
            "created": created,
            "created_characters": created_summary,
            "skipped_unused_in_pending": skipped_unused,
            "total_registered_in_project": len(get_project_characters(project_index, pid)),
            "project_index_path": str(index_path),
        }, ensure_ascii=False, indent=2))

    if getattr(args, "rebind_plan", False) and Path(paths["plan_path"]).is_file():
        rebind_ns = argparse.Namespace(
            project_root=args.project_root,
            episode=args.episode,
            project_id=pid,
            segments="",
            no_use_characters=False,
            include_done=False,
            dry_run=False,
            ledger_path=getattr(args, "ledger_path", ""),
            min_gap_sec=getattr(args, "min_gap_sec", 35.0),
            max_per_hour=getattr(args, "max_per_hour", DEFAULT_VIDEO_MAX_PER_HOUR),
            max_per_day=getattr(args, "max_per_day", DEFAULT_VIDEO_MAX_PER_DAY),
            max_session_credits=getattr(args, "max_session_credits", 120.0),
            max_daily_credits=getattr(args, "max_daily_credits", 0.0),
            min_remaining_credits=getattr(args, "min_remaining_credits", 100.0),
            breaker_cooldown_sec=getattr(args, "breaker_cooldown_sec", 2100.0),
            block_peak=bool(getattr(args, "block_peak", False)),
            max_recaptcha_10m=getattr(args, "max_recaptcha_10m", 8),
            char_cooldown_sec=getattr(args, "char_cooldown_sec", 900.0),
            upscale_post_video_cooldown=float(getattr(args, "upscale_post_video_cooldown", 600.0)),
        )
        return cmd_rebind_plan(rebind_ns)
    return EXIT_OK


def _extract_job_input_image_hashes(job: dict[str, Any]) -> list[str]:
    """提取单条视频任务中所有输入参考图/首尾帧的 SHA-256 哈希（去重保序）。"""
    raw_paths: list[str] = []
    for key in ("start_image", "end_image"):
        v = str(job.get(key) or "").strip()
        if v:
            raw_paths.append(v)
    for v in (job.get("reference_images") or []):
        sv = str(v or "").strip()
        if sv:
            raw_paths.append(sv)
    gargs = [str(x) for x in (job.get("gflow_args") or [])]
    if gargs:
        parsed_g = _parse_video_cli_args(gargs)
        for v_g in (parsed_g.get("start_image"), parsed_g.get("end_image")):
            sv_g = str(v_g or "").strip()
            if sv_g:
                raw_paths.append(sv_g)
        for r_g in (parsed_g.get("reference_images") or []):
            sr_g = str(r_g or "").strip()
            if sr_g:
                raw_paths.append(sr_g)

    hashes: list[str] = []
    seen: set[str] = set()
    for rp in raw_paths:
        p = Path(rp)
        if p.is_file():
            h = str(compute_file_sha256(p) or "").strip().lower()
            if h and h not in seen:
                seen.add(h)
                hashes.append(h)
    return hashes


def _inspect_video_job_media_inputs(job: dict[str, Any]) -> tuple[int, list[str]]:
    """按统一 SDK 槽位契约与共享参数解析器统计本地上传数并检测非法放入 --ref 槽位的站内 UUID。"""
    gargs = [str(x) for x in (job.get("gflow_args") or [])]
    if gargs:
        parsed = _parse_video_cli_args(gargs)
        start_img = str(parsed.get("start_image") or "").strip()
        end_img = str(parsed.get("end_image") or "").strip()
        ref_imgs = [str(v or "").strip() for v in (parsed.get("reference_images") or []) if str(v or "").strip()]
    else:
        start_img = str(job.get("start_image") or "").strip()
        end_img = str(job.get("end_image") or "").strip()
        ref_imgs = [str(v or "").strip() for v in (job.get("reference_images") or []) if str(v or "").strip()]
    return classify_video_media_inputs(start_img, end_img, ref_imgs)


def _count_video_job_local_uploads(job: dict[str, Any]) -> int:
    """按统一规则统计单条视频任务中真正需要本地上传的媒体数（仅首尾帧支持站内 UUID）。"""
    local_cnt, _ = _inspect_video_job_media_inputs(job)
    return local_cnt


def _count_video_job_uuid_fallback_uploads(
    job: dict[str, Any],
    *,
    profile: str = "",
    db_path: str | Path | None = None,
    use_gflow_db: bool = True,
    sha_cache: dict[Any, str] | None = None,
) -> int:
    """统计视频首尾帧站内 UUID 中在只读 gflow.db 里存在校验通过本地副本（允许触发 frame_ref_upload_fallback）的槽位数。"""
    gargs = [str(x) for x in (job.get("gflow_args") or [])]
    if gargs:
        parsed = _parse_video_cli_args(gargs)
        start_img = str(parsed.get("start_image") or "").strip()
        end_img = str(parsed.get("end_image") or "").strip()
    else:
        start_img = str(job.get("start_image") or "").strip()
        end_img = str(job.get("end_image") or "").strip()
    return count_verified_uuid_fallback_uploads(
        [start_img, end_img],
        profile=profile,
        db_path=db_path,
        use_gflow_db=use_gflow_db,
        sha_cache=sha_cache,
    )


def _extract_job_profile(job: dict[str, Any]) -> str:
    direct = str(job.get("profile") or "").strip()
    option = _extract_cli_profile(job.get("gflow_args") or [])
    if direct and option and direct != option:
        raise ValueError(f"片段 {job.get('segment_id')} 的 profile={direct!r} 与 gflow_args 账号 {option!r} 冲突")
    return direct or option


def _resolve_session_profile(cli_profile: str, profiles: Iterable[str]) -> str:
    explicit = {profile for profile in profiles if profile}
    if len(explicit) > 1:
        raise ValueError(f"任务中混排多个 profile {sorted(explicit)}，请按 --segments/--wave 分账号执行")
    plan_profile = next(iter(explicit), "")
    if cli_profile and plan_profile and cli_profile != plan_profile:
        raise ValueError(f"任务 profile={plan_profile!r} 与命令行 --profile={cli_profile!r} 冲突")
    return cli_profile or plan_profile or _current_default_profile()


def cmd_run(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(getattr(args, "gflow_bin", ""))
    if _explicit_cold_block(args, gflow_bin):
        return EXIT_HARD_BLOCK

    if args.batch_size > 5 and not args.allow_large_batch:
        print("错误：默认限制 --batch-size <= 5；确需放大请追加 --allow-large-batch。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    ep = str(paths["episode"])
    plan_path = Path(paths["plan_path"])
    state_path = Path(paths["state_path"])
    log_path = Path(paths["log_path"])
    progress_md = Path(paths["progress_md_path"])
    policy = _make_policy(args)

    if args.rebuild_plan or not plan_path.is_file():
        with SingleFlightLock(state_path.with_suffix(".lock").resolve()):
            if args.rebuild_plan or not plan_path.is_file():
                plan = build_flow_plan(
                    project_root=Path(args.project_root),
                    episode=args.episode,
                    batch_size=args.batch_size,
                    as_of_date=args.as_of_date,
                    flow_tier=args.flow_tier,
                    use_characters=args.use_characters,
                    max_credits_override=args.max_credits_per_job,
                    project_id=args.project_id,
                    project_name=args.project_name,
                    profile=args.profile,
                    pass_veo_duration=getattr(args, "pass_veo_duration", False),
                    omit_duration=getattr(args, "omit_duration", False),
                )
                atomic_write_json(plan_path, plan)
            else:
                plan = load_json_safe(plan_path, default={}) or {}
    else:
        plan = load_json_safe(plan_path, default={}) or {}

    if not plan.get("ok"):
        print(json.dumps({"ok": False, "errors": plan.get("errors", [])}, ensure_ascii=False, indent=2), file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    plan_digest = canonical_json_digest(plan)

    def has_unreconciled_segments(snapshot: dict[str, Any]) -> bool:
        uncertain = [sid for sid, info in snapshot["segments"].items() if info.get("status") == "IN_FLIGHT_UNCERTAIN"]
        if uncertain and not args.retry_uncertain:
            print(f"片段 {uncertain} 仍为 IN_FLIGHT_UNCERTAIN，请先核对结果，确认未生成后可用 --retry-uncertain 续跑。",
                  file=sys.stderr)
            return True
        return False

    state = _load_state(state_path)
    if has_unreconciled_segments(state):
        return EXIT_UNCERTAIN_IN_FLIGHT

    actionable = [j for j in (plan.get("jobs") or []) if j.get("actionable")]
    seg_filter = {s.strip() for s in args.segments.split(",") if s.strip()} if args.segments else set()
    pending: list[dict[str, Any]] = []
    for j in actionable:
        sid = j["segment_id"]
        st = (state["segments"].get(sid) or {}).get("status", "PENDING")
        if st in ("DONE", "UPSCALED") and not args.force:
            continue
        if seg_filter and sid not in seg_filter:
            continue
        if args.wave and int(j.get("wave_id") or 1) != int(args.wave):
            continue
        pending.append(j)

    if not args.wave and not seg_filter:
        # 默认按波次分断：每次最多跑 max_waves 波
        wave_ids = sorted({int(j.get("wave_id") or 1) for j in pending})[: max(1, int(args.max_waves))]
        pending = [j for j in pending if int(j.get("wave_id") or 1) in wave_ids]
    if args.limit and args.limit > 0:
        pending = pending[: args.limit]

    cli_profile = str(getattr(args, "profile", "") or "").strip()
    worker_mock_ipc = bool(getattr(args, "worker_mock_ipc", False))
    try:
        session_profile = _resolve_session_profile(cli_profile, (_extract_job_profile(j) for j in pending))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    if pending and not args.dry_run and not worker_mock_ipc and not session_profile:
        print("无法确定执行账号，请显式传入 --profile 或配置默认 profile。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    gov = _get_governor(args, profile=session_profile)
    summary = gov.summarize(policy)
    if (
        summary.get("recent_waf_recovery")
        and not args.allow_large_batch
        and not seg_filter
        and len(pending) > 3
    ):
        orig_pending_len = len(pending)
        pending = pending[:3]
        print(
            f"[WAF 60m恢复降档] 检测到处于 WAF 恢复期（冷静期解锁后 60 分钟），自动将单波提交上限从 {orig_pending_len} 条压降至 3 条"
            f"（对齐 3 条/波 × 2 波/h = 6 条/h；传 --allow-large-batch 可覆盖）。",
            file=sys.stderr,
        )

    if not getattr(args, "allow_360p", False):
        for j in pending:
            if _has_360p_resolution(j.get("gflow_args") or []):
                print(
                    f"[{j.get('segment_id', '')}] 正片规则禁止 360p 生成（请统一使用 720p 原生生成 → 1080p 超分；确需草稿测试请显式加 --allow-360p）",
                    file=sys.stderr,
                )
                return EXIT_VALIDATION_ERROR

    if not args.dry_run and (blocked := gov.network_block()) is not None:
        print(blocked[1], file=sys.stderr)
        return blocked[0]
    try:
        effective_mode = _select_session_mode(args, gflow_bin, None, "generate_video")
    except VideoWarmSessionStartupError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    daemon_running_flag = False

    # 统一预检（覆盖 --dry-run 与正式执行）：视频 reference_images (--ref) 仅支持本地路径，严禁传入站内媒体 UUID
    for j_chk in pending:
        _, bad_uuids_chk = _inspect_video_job_media_inputs(j_chk)
        if bad_uuids_chk:
            print(
                f"错误：片段 {j_chk.get('segment_id')} 的视频 reference_images (--ref) 仅支持本地文件路径，"
                f"不支持站内媒体 UUID: {bad_uuids_chk}",
                file=sys.stderr,
            )
            return EXIT_VALIDATION_ERROR

    if args.dry_run:
        _refresh_dashboard(plan, state, gov, policy, progress_md)
        print(json.dumps({
            "ok": True,
            "dry_run": True,
            "episode": ep,
            "session_mode": effective_mode,
            "daemon_running": daemon_running_flag,
            "daemon_healthy": False,
            "daemon_jobs_run": 0,
            "selected_count": len(pending),
            "selected_segments": [
                {
                    "segment_id": j["segment_id"],
                    "wave_id": j.get("wave_id"),
                    "subcmd": j["subcmd"],
                    "model": j["model_alias"],
                    "est_uploads": _inspect_video_job_media_inputs(j)[0],
                    "out_file": j["out_file"],
                    "gflow_args": j["gflow_args"],
                }
                for j in pending
            ],
            "progress_md": str(progress_md),
            "traffic": gov.summarize(policy),
        }, ensure_ascii=False, indent=2))
        return EXIT_OK

    if not pending:
        print(json.dumps({
            "ok": True,
            "message": "当前波次/筛选条件无待执行片段",
            "session_mode": effective_mode,
            "daemon_running": daemon_running_flag,
            "progress_md": str(progress_md),
        }, ensure_ascii=False, indent=2))
        return EXIT_OK

    if effective_mode not in ("warm", "daemon") and not worker_mock_ipc and not gflow_bin:
        print("错误：未找到 gflow 可执行文件", file=sys.stderr)
        return 1

    with flow_state_locks(_flow_lock_path(args, gov, profile=session_profile), state_path):
        try:
            latest_plan = load_json_safe(plan_path, default=None)
        except (OSError, ValueError):
            latest_plan = None
        if not isinstance(latest_plan, dict) or not latest_plan.get("ok") or canonical_json_digest(latest_plan) != plan_digest:
            print(
                f"检测到计划文件 {plan_path} 在获取状态锁前已变更（如并发执行了 plan / rebind-plan），"
                "为防止使用旧项目、旧角色或旧账号配置执行，已中止本次运行，请重新运行。",
                file=sys.stderr,
            )
            return EXIT_VALIDATION_ERROR
        prior_segments = state["segments"]
        state = _load_state(state_path)
        if has_unreconciled_segments(state):
            return EXIT_UNCERTAIN_IN_FLIGHT
        pending = [
            job for job in pending
            if (state["segments"].get(job["segment_id"]) or {}).get("status") not in ("DONE", "UPSCALED")
            or (args.force and prior_segments.get(job["segment_id"]) == state["segments"].get(job["segment_id"]))
        ]
        _refresh_dashboard(plan, state, gov, policy, progress_md)
        if not pending:
            print(json.dumps({"ok": True, "message": "所选片段已完成"}, ensure_ascii=False))
            return EXIT_OK
        Path(paths["raw_video_dir"]).mkdir(parents=True, exist_ok=True)
        index_path = Path(paths["project_index_path"])
        cache_dir = Path(paths["neutral_refs_cache_dir"])
        project_index = load_project_index(index_path, episode=ep, project_root=str(paths["project_root"]))
        sync_index_from_state(
            project_index, state, plan=plan,
            rotate_every_segments=getattr(args, "rotate_every_segments", None),
        )
        rotate_cap = int(project_index.get("rotate_every_segments") or DEFAULT_ROTATE_EVERY_SEGMENTS)
        allow_over_cap = bool(getattr(args, "allow_over_project_cap", False))
        if (blocked := gov.network_block()) is not None:
            print(blocked[1], file=sys.stderr)
            return blocked[0]
        if effective_mode == "cold" and not getattr(args, "skip_credit_probe", False):
            need = sum(float(j.get("est_credits") or 0.0) for j in pending)
            c_ok, rem, c_msg, c_code = _probe_live_credits(gflow_bin, session_profile, policy, need, gov)
            if not c_ok:
                print(c_msg, file=sys.stderr)
                return c_code

        session_credits = 0.0
        completed: list[str] = []
        prev_wave: int | None = None
        prev_job_mode = ""
        active_worker: VideoWarmSessionClient | VideoDaemonSessionClient | None = None
        cli_or_env_v_db = str(
            getattr(args, "gflow_db", "")
            or os.environ.get("GFLOW_CLI_DB_PATH", "")
            or os.environ.get("GFLOW_DB_PATH", "")
            or ""
        ).strip()
        has_explicit_v_db = bool(cli_or_env_v_db) and cli_or_env_v_db.lower() not in {"none", "off", "disable", "disabled"}
        use_video_gflow_db = (cli_or_env_v_db.lower() not in {"none", "off", "disable", "disabled"}) and (
            has_explicit_v_db or not worker_mock_ipc
        )
        auto_v_db = resolve_profile_db_path(session_profile) if (use_video_gflow_db and not has_explicit_v_db) else None
        explicit_v_db = cli_or_env_v_db if has_explicit_v_db else (str(auto_v_db) if auto_v_db else "")
        dispatch_lock_path = resolve_global_dispatch_lock_path(_flow_lock_path(args, gov, profile=session_profile))
        video_sha_cache: dict[Any, str] = {}

        try:
            for idx, j in enumerate(pending):
                sid = j["segment_id"]
                job_mode = str(j.get("mode") or j.get("subcmd") or "t2v").strip().lower()
                job_profile = _extract_job_profile(j)
                job_img_hashes = _extract_job_input_image_hashes(j)

                cur_wave = int(j.get("wave_id") or 1)
                job_pid = (
                    _extract_flag_value(j.get("gflow_args") or [], "--project")
                    or str(j.get("project_id") or "").strip()
                    or str(project_index.get("active_project_id") or "").strip()
                    or str(state.get("flow_project_id") or "").strip()
                )
                if job_pid and not allow_over_cap:
                    p_entry = (project_index.get("projects") or {}).get(job_pid)
                    if isinstance(p_entry, dict):
                        p_status = str(p_entry.get("status") or "active")
                        p_count = int(p_entry.get("submitted_count") or 0)
                        if p_status == "archived" or p_count >= rotate_cap:
                            print(
                                f"错误：片段 {sid} 指向的 Flow Project ({job_pid}) 状态为 '{p_status}'，"
                                f"累计提交 {p_count} 段已达轮换阈值 {rotate_cap} 段。\n"
                                f"请先在 Flow 新建干净 Project，并执行：\n"
                                f"  1) register-project --project-id <NEW_PID> --archive-previous\n"
                                f"  2) setup-characters --project-id <NEW_PID> --portrait-only --only-used-in-pending --rebind-plan\n"
                                f"若确需继续使用该老项目，请显式追加 --allow-over-project-cap。",
                                file=sys.stderr,
                            )
                            return EXIT_VALIDATION_ERROR

                if idx > 0:
                    is_cross_wave = prev_wave is not None and cur_wave != prev_wave
                    summary = gov.summarize(policy)
                    if is_cross_wave:
                        if active_worker is not None:
                            active_worker.close(force_stop=False)
                            active_worker = None
                        lo = float(getattr(args, "wave_rest_min", 720.0))
                        hi = float(getattr(args, "wave_rest_max", 900.0))
                        if summary.get("recent_waf_recovery"):
                            lo = max(lo, 900.0)
                            hi = max(hi, 1200.0)
                    else:
                        eff_min_gap = float(summary.get("effective_min_gap_sec", policy.min_gap_sec))
                        lo = max(float(getattr(args, "cooldown_min", 75.0)), eff_min_gap)
                        hi = max(float(getattr(args, "cooldown_max", 105.0)), eff_min_gap)
                        if summary.get("recent_waf_recovery") or (
                            bool(getattr(policy, "apply_peak_slowdown", False)) and summary.get("is_peak_hours")
                        ):
                            lo = max(lo, 90.0)
                            hi = max(hi, 120.0)
                        if job_mode == "r2v" or prev_job_mode == "r2v":
                            r2v_extra = float(getattr(policy, "r2v_extra_gap_sec", 20.0))
                            lo += r2v_extra
                            hi += r2v_extra
                        s2s_wait = float(summary.get("video_s2s_wait_sec") or 0.0)
                        finish_wait = float(summary.get("video_finish_floor_wait_sec") or 0.0)
                        pacing_wait = max(s2s_wait, finish_wait)
                        if pacing_wait > 0.0:
                            lo = max(lo, pacing_wait)
                            hi = max(hi, lo + 20.0)
                    sleep_s = random.uniform(min(lo, hi), max(lo, hi))
                    if sleep_s > 0:
                        time.sleep(sleep_s)

                est_video_uploads, invalid_video_uuid_refs = _inspect_video_job_media_inputs(j)
                if invalid_video_uuid_refs:
                    err_uuid = (
                        f"[{sid}] 视频 --ref (reference_images) 仅支持本地文件路径，不支持站内媒体 UUID: "
                        f"{invalid_video_uuid_refs}"
                    )
                    print(err_uuid, file=sys.stderr)
                    return EXIT_VALIDATION_ERROR
                est_video_fb_uploads = _count_video_job_uuid_fallback_uploads(
                    j,
                    profile=session_profile,
                    db_path=explicit_v_db or None,
                    use_gflow_db=use_video_gflow_db,
                    sha_cache=video_sha_cache,
                )
                creating_new_project = not bool(job_pid)
                if not getattr(args, "skip_heat_rest", False) and not worker_mock_ipc:
                    heat_summary = gov.summarize(policy, creating_new_project=creating_new_project)
                    if heat_summary.get("video_heat_rest_due"):
                        heat_rem = float(heat_summary.get("video_heat_rest_remaining_sec") or 0.0)
                        heat_lo = float(heat_summary.get("effective_video_heat_rest_min_sec") or 2100.0)
                        heat_hi = max(heat_lo, float(heat_summary.get("effective_video_heat_rest_max_sec") or 2700.0))
                        heat_reasons = " / ".join(heat_summary.get("video_heat_rest_reasons") or [])
                        if effective_mode == "daemon":
                            if active_worker is not None:
                                active_worker.close(force_stop=False)
                                active_worker = None
                            _refresh_dashboard(plan, state, gov, policy, progress_md)
                            print(
                                f"[Flow视频热度大休] {sid} 命中视频连续运行/高热大休门禁（{heat_reasons}）："
                                f"daemon 模式禁止单 Chrome 连续运行超 2h 或高热硬拉，请先优雅停止热守护（daemon stop）"
                                f"并静置排空至满 {heat_lo / 60.0:.0f}–{heat_hi / 60.0:.0f} 分钟（当前还需约 {heat_rem:.0f}s），"
                                f"大休满期后将自动清零热度窗（低热且未满 2h 自动跳过）。",
                                file=sys.stderr,
                            )
                            return EXIT_TRAFFIC_CAP
                        if active_worker is not None:
                            active_worker.close(force_stop=False)
                            active_worker = None
                        heat_sleep = random.uniform(heat_rem, heat_rem + max(0.0, heat_hi - heat_lo))
                        if heat_sleep > 0.0:
                            print(
                                f"[Flow视频热度大休] {sid} 命中视频高热大休（{heat_reasons}），"
                                f"已释放会话并静置排空 {heat_sleep:.1f}s ...",
                                file=sys.stderr,
                            )
                            time.sleep(heat_sleep)
                        gov.record_heat_rest()
                ok, wait_s, reason, code = gov.check_pre_submit(
                    float(j["est_credits"]),
                    session_credits,
                    policy,
                    action=job_mode,
                    input_image_hashes=job_img_hashes,
                    has_uploads=(est_video_uploads > 0),
                    est_uploads=est_video_uploads,
                    fallback_uploads=est_video_fb_uploads,
                )
                if not ok:
                    if active_worker is not None:
                        active_worker.close(force_stop=False)
                        active_worker = None
                    _refresh_dashboard(plan, state, gov, policy, progress_md)
                    print(reason, file=sys.stderr)
                    return code
                if wait_s > 0:
                    time.sleep(wait_s)

                job_effective_mode = effective_mode
                if active_worker is None and effective_mode != "cold":
                    try:
                        daemon_info = _job_daemon_probe(args, gov, profile=session_profile)
                        job_effective_mode = _select_session_mode(args, gflow_bin, daemon_info, "generate_video")
                        active_worker = _start_job_session(
                            args, job_effective_mode, gflow_bin, gov, policy,
                            "generate_video", paths["raw_video_dir"], profile=session_profile,
                        )
                    except VideoWarmSessionStartupError as exc:
                        print(exc, file=sys.stderr)
                        return exc.exit_code
                if isinstance(active_worker, VideoDaemonSessionClient):
                    job_effective_mode = "daemon"
                    daemon_running_flag = True
                session = _session_telemetry(active_worker, job_effective_mode)
                seg_session_mode = session["session_mode"]
                chrome_launch = session["chrome_launch"]
                check_health = active_worker is not None and not chrome_launch

                state["segments"][sid] = {
                    "status": "IN_FLIGHT_UNCERTAIN",
                    "profile": session_profile,
                    "started_at": iso_now(),
                    "model": j["model_alias"],
                    "subcmd": j["subcmd"],
                    "wave_id": cur_wave,
                    "project_id": job_pid,
                    "session_mode": seg_session_mode,
                }
                _save_state(state_path, state)
                append_jsonl(
                    log_path,
                    {
                        "event": "SUBMIT_START",
                        "episode": ep,
                        "segment_id": sid,
                        "wave_id": cur_wave,
                        "model": j["model_alias"],
                        "project_id": job_pid,
                        "session_mode": seg_session_mode,
                    },
                )

                up_recs: list[dict[str, Any]] = []
                with _stage_neutral_ref_args(
                    j["gflow_args"],
                    cache_dir=cache_dir,
                    upload_records=up_recs,
                ) as staged_args:
                    worker_payload = _gflow_args_to_video_worker_payload(
                        sid,
                        staged_args,
                        paths["raw_video_dir"],
                        timeout_s=float(getattr(args, "timeout", 900)),
                        check_health=check_health,
                    )
                    worker_payload["profile"] = session_profile
                    worker_payload["recent_waf_recovery"] = bool(gov.summarize(policy).get("recent_waf_recovery"))
                    if idx == 0 and active_worker is not None and not worker_mock_ipc and not getattr(args, "skip_credit_probe", False):
                        worker_payload["min_available_credits"] = max(
                            policy.min_remaining_credits, sum(float(job.get("est_credits") or 0) for job in pending)
                        )
                    direct_uploads = int(worker_payload.get("upload_tokens") or 0)
                    est_max_video_uploads = direct_uploads + est_video_fb_uploads
                    upload_tokens = est_max_video_uploads
                    unconfirmed_uploads = {
                        "upload_tokens": est_max_video_uploads,
                        "uploads_sent": None if est_max_video_uploads else False,
                        "upload_uncertain": est_max_video_uploads > 0,
                    }
                    submit_start_ts = time.time()

                    w_ok = False
                    rc = 1
                    req_sent: bool | None = None
                    w_stdout = ""
                    err_stderr_full = ""
                    media_id = ""
                    workflow_id = ""
                    proj_id = ""
                    real_credits: float | None = None
                    charged: Any = None
                    error_type = ""
                    w_session_dead = False
                    worker_failure: dict[str, Any] | None = None
                    route_meta: dict[str, Any] = {}
                    w_uploads_sent: bool | None = None
                    w_upload_uncertain: bool | None = None
                    has_upload_receipt = False

                    if job_effective_mode in ("warm", "daemon"):
                        if active_worker is not None:
                            mock_worker = worker_mock_ipc or getattr(active_worker, "mock_ipc", False)
                            if mock_worker:
                                for mk in ("mock_behavior", "mock_error", "mock_credits_used", "mock_healthy"):
                                    if mk in j:
                                        worker_payload[mk] = j[mk]
                            try:
                                with GlobalDispatchLock(
                                    dispatch_lock_path,
                                    profile=session_profile,
                                    action=job_mode,
                                    job_id=sid,
                                ):
                                    submit_start_ts = time.time()
                                    w_res = active_worker.generate_video(
                                        worker_payload,
                                        timeout=float(getattr(args, "timeout", 900)),
                                    )
                            except subprocess.TimeoutExpired:
                                active_worker.close(force_stop=False)
                                active_worker = None
                                gov.record_event(
                                    job_mode,
                                    ep,
                                    sid,
                                    0.0,
                                    "TIMEOUT",
                                    124,
                                    model=j["model_alias"],
                                    recaptcha_tokens=1,
                                    submit_start_ts=submit_start_ts,
                                    submit_tokens=1,
                                    **unconfirmed_uploads,
                                    chrome_launch=chrome_launch,
                                    session_mode=seg_session_mode,
                                    chrome_launch_id=session.get("chrome_launch_id", ""),
                                    input_image_hashes=job_img_hashes,
                                )
                                state["segments"][sid].update(
                                    unconfirmed_uploads, next_action="reconcile",
                                    error="flow_video_worker 执行超时，保留在途标记，禁止自动重试",
                                )
                                _save_state(state_path, state)
                                append_jsonl(
                                    log_path,
                                    {
                                        "event": "TIMEOUT",
                                        **unconfirmed_uploads,
                                        "segment_id": sid,
                                        "project_id": job_pid,
                                        "session_mode": seg_session_mode,
                                    },
                                )
                                _refresh_dashboard(plan, state, gov, policy, progress_md)
                                print(f"[{sid}] 视频生成超时，保留 IN_FLIGHT_UNCERTAIN（零自动重试）", file=sys.stderr)
                                return EXIT_UNCERTAIN_IN_FLIGHT

                            w_session_dead = bool(w_res.get("session_dead"))
                            if w_session_dead:
                                active_worker.close(force_stop=True)
                                active_worker = None

                            w_ok = bool(w_res.get("ok"))
                            worker_failure = None if w_ok else w_res
                            route_meta = {key: w_res[key] for key in ("route", "visibility", "retried") if key in w_res}
                            rc = int(w_res.get("exit_code") if w_res.get("exit_code") is not None else (0 if w_ok else 1))
                            req_sent = w_res.get("request_sent") if isinstance(w_res.get("request_sent"), bool) else None
                            w_stderr = str(w_res.get("stderr") or "").strip()
                            failure_reasons = w_res.get("failure_reasons") or []
                            detail = str(w_res.get("detail") or "").strip()
                            error_type = str(w_res.get("error_type") or "").strip()
                            err_parts = [p for p in [w_stderr, " ".join(str(x) for x in failure_reasons if x), detail] if p]
                            err_stderr_full = " | ".join(err_parts)
                            media_id = str(w_res.get("media_id") or "").strip()
                            workflow_id = str(w_res.get("workflow_id") or "").strip()
                            proj_id = str(w_res.get("project_id") or "").strip()
                            real_credits = _to_float_or_none(w_res.get("quoted_credits", w_res.get("credits_used")))
                            charged = w_res.get("charged")
                            measured_count = w_res.get("upload_tokens")
                            if measured_count is None:
                                measured_count = w_res.get("uploaded_refs_count")
                            if w_res.get("uploads_sent") is not None:
                                w_uploads_sent = bool(w_res.get("uploads_sent"))
                            if w_res.get("upload_uncertain") is not None:
                                w_upload_uncertain = bool(w_res.get("upload_uncertain"))
                            has_upload_receipt = any(
                                value is not None for value in (measured_count, w_uploads_sent, w_upload_uncertain)
                            )
                            if measured_count is not None:
                                upload_tokens = int(measured_count)
                            elif w_uploads_sent is False and not w_upload_uncertain:
                                upload_tokens = 0
                            ret_v_profile = str(w_res.get("profile") or "").strip()
                            if w_ok:
                                mock_v_compat = mock_worker and ret_v_profile == "mock" and not cli_profile and not job_profile
                                if not mock_v_compat and (not session_profile or ret_v_profile != session_profile):
                                    w_ok = False
                                    rc = 1
                                    req_sent = True
                                    worker_failure = {
                                        **(w_res if isinstance(w_res, dict) else {}),
                                        "request_sent": True,
                                        "next_action": "reconcile",
                                    }
                                    err_stderr_full = (
                                        f"worker 回传 profile={ret_v_profile!r} 缺失或与预期有效 profile={session_profile!r} 不一致，拒绝归档待对账"
                                    )
                    else:
                        cold_args = _headed_video_args(staged_args)
                        if session_profile and not _extract_flag_value(cold_args, "--profile"):
                            cold_args = _insert_before_double_dash(cold_args, ["--profile", session_profile])
                        try:
                            with GlobalDispatchLock(
                                dispatch_lock_path,
                                profile=session_profile,
                                action=job_mode,
                                job_id=sid,
                            ):
                                submit_start_ts = time.time()
                                res = _run_gflow(gflow_bin, cold_args, timeout=args.timeout)
                        except subprocess.TimeoutExpired:
                            res = subprocess.CompletedProcess(cold_args, 124, "", "gflow 视频提交结果超时")
                        payload = business_json(res.stdout, failed=bool(res.returncode))
                        media_id, proj_id, real_credits = _extract_media_meta(payload)
                        workflow_id = str(payload.get("workflow_id") or "").strip()
                        route_meta = {key: payload[key] for key in ("route", "visibility", "retried") if key in payload}
                        rc = int(res.returncode)
                        ret_profile = str(payload.get("profile") or "").strip()
                        profile_conflict = bool(ret_profile and ret_profile != session_profile)
                        w_ok = rc == 0 and bool(media_id) and not profile_conflict
                        w_stdout = res.stdout or ""
                        err_stderr_full = res.stderr or ""
                        if rc == 0 and not w_ok:
                            rc = 1
                            req_sent = True
                            worker_failure = {"request_sent": True, "next_action": "reconcile"}
                            if profile_conflict:
                                proj_id = ""
                                err_stderr_full = (
                                    f"视频 CLI 回传 profile={ret_profile!r} 与会话账号 "
                                    f"{session_profile!r} 冲突，拒绝归档待对账"
                                )
                            else:
                                err_stderr_full = "视频 CLI 成功响应缺少已生成的 media_id"

                eff_pid = proj_id or job_pid
                if eff_pid and not state.get("flow_project_id"):
                    state["flow_project_id"] = eff_pid

                if not w_ok:
                    err_for_classify = err_stderr_full
                    if error_type and error_type not in err_for_classify:
                        err_for_classify = f"{error_type}: {err_for_classify}" if err_for_classify else error_type
                    failure = decode_gflow_failure(rc, w_stdout, err_for_classify, worker_failure)
                    if req_sent is None:
                        req_sent = failure["request_sent"]
                    else:
                        failure["request_sent"] = req_sent
                    cat, msg = classify_gflow_failure(rc, w_stdout, err_for_classify, worker_failure)
                    waf = is_waf_failure(rc, w_stdout, err_for_classify, worker_failure)
                    reconcile = needs_reconciliation(failure)

                    if active_worker is not None:
                        force_stop_daemon = bool(w_session_dead or waf or cat == "AUTH_OR_CAPTCHA")
                        active_worker.close(force_stop=force_stop_daemon)
                        active_worker = None

                    is_local_fail = is_local_pre_submit_failure(rc, req_sent)
                    rec_tokens = 0 if is_local_fail else 1
                    sub_tokens = 0 if is_local_fail else 1
                    if is_local_fail and not has_upload_receipt:
                        up_tokens = 0
                        eff_uploads_sent = False
                        eff_upload_uncertain = False
                    elif w_uploads_sent is not None or w_upload_uncertain is not None:
                        up_tokens = upload_tokens
                        eff_uploads_sent = w_uploads_sent
                        eff_upload_uncertain = bool(w_upload_uncertain)
                    else:
                        up_tokens = upload_tokens
                        eff_uploads_sent = False if upload_tokens == 0 else None
                        eff_upload_uncertain = upload_tokens > 0
                    eff_chrome_launch = chrome_launch

                    gov.record_event(
                        job_mode,
                        ep,
                        sid,
                        0.0,
                        cat,
                        rc,
                        model=j["model_alias"],
                        recaptcha_tokens=rec_tokens,
                        submit_start_ts=submit_start_ts,
                        submit_tokens=sub_tokens,
                        upload_tokens=up_tokens,
                        uploads_sent=eff_uploads_sent,
                        upload_uncertain=eff_upload_uncertain,
                        request_sent=req_sent,
                        chrome_launch=eff_chrome_launch,
                        session_mode=seg_session_mode,
                        chrome_launch_id=session.get("chrome_launch_id", ""),
                        input_image_hashes=job_img_hashes,
                        is_waf=waf,
                    )
                    if cat == "AUTH_OR_CAPTCHA":
                        gov.trip_breaker(msg, requires_manual_reset=True, is_waf=waf, policy=policy)
                        exit_code = EXIT_AUTH_OR_CAPTCHA
                    elif cat == "RATE_LIMIT_OR_QUOTA":
                        _trip_video_rate_limit_breaker(gov, policy, msg, w_stdout, err_stderr_full)
                        exit_code = EXIT_TRAFFIC_CAP
                    elif cat == "CREDIT_GUARD_ABORT":
                        exit_code = EXIT_CREDIT_GUARD
                    elif cat == "CONTENT_POLICY":
                        exit_code = EXIT_CONTENT_POLICY
                    else:
                        exit_code = rc or 1

                    fail_seg_state: dict[str, Any] = {
                        "status": "IN_FLIGHT_UNCERTAIN" if reconcile else (
                            "BLOCKED_CREDITS" if cat == "CREDIT_GUARD_ABORT" else "FAILED"
                        ),
                        "request_sent": req_sent,
                        "next_action": "reconcile" if reconcile else failure.get("next_action"),
                        "operation_id": failure.get("operation_id"),
                        "failed_at": iso_now(),
                        "category": cat,
                        "error": msg,
                        "exit_code": rc,
                        "project_id": eff_pid,
                        "profile": session_profile,
                        "upload_tokens": up_tokens,
                        "uploads_sent": eff_uploads_sent,
                        "upload_uncertain": eff_upload_uncertain,
                        "session_mode": seg_session_mode,
                    }
                    if media_id:
                        fail_seg_state["media_id"] = media_id
                    if workflow_id:
                        fail_seg_state["workflow_id"] = workflow_id
                    if charged is not None:
                        fail_seg_state["charged"] = charged
                    if error_type:
                        fail_seg_state["error_type"] = error_type
                    state["segments"][sid] = fail_seg_state
                    _save_state(state_path, state)
                    stdout_tail = w_stdout[-1200:]
                    stderr_tail = err_stderr_full[-1200:]
                    fail_log_rec: dict[str, Any] = {
                        "event": "TIMEOUT" if rc == 124 else "SUBMIT_FAIL",
                        "upload_tokens": up_tokens,
                        "uploads_sent": eff_uploads_sent,
                        "upload_uncertain": eff_upload_uncertain,
                        "segment_id": sid,
                        "project_id": eff_pid,
                        "category": cat,
                        "exit_code": rc,
                        "session_mode": seg_session_mode,
                        "stdout_tail": stdout_tail,
                        "stderr_tail": stderr_tail,
                    }
                    if media_id:
                        fail_log_rec["media_id"] = media_id
                    if workflow_id:
                        fail_log_rec["workflow_id"] = workflow_id
                    if charged is not None:
                        fail_log_rec["charged"] = charged
                    if error_type:
                        fail_log_rec["error_type"] = error_type
                    append_jsonl(log_path, fail_log_rec)
                    _refresh_dashboard(plan, state, gov, policy, progress_md)
                    tail_hint = _format_stdio_tails(w_stdout, err_stderr_full)
                    print(f"[{sid}] 停机（零自动重试）: {msg}" + (f"\n{tail_hint}" if tail_hint else ""), file=sys.stderr)
                    return EXIT_UNCERTAIN_IN_FLIGHT if reconcile and cat != "AUTH_OR_CAPTCHA" else exit_code

                out_file = Path(j["out_file"])
                spent = float(real_credits if real_credits is not None else j["est_credits"])
                ok_uploads_sent = (
                    w_uploads_sent
                    if w_uploads_sent is not None
                    else (False if upload_tokens == 0 else None)
                )
                ok_upload_uncertain = (
                    bool(w_upload_uncertain)
                    if w_upload_uncertain is not None
                    else (upload_tokens > 0)
                )
                # stat 一次，文件在回执后丢失、大小不足或不可读取时仍保留远端操作证据。
                try:
                    out_stat = out_file.stat()
                    size_bytes = out_stat.st_size if stat.S_ISREG(out_stat.st_mode) else 0
                except OSError:
                    size_bytes = 0
                output_invalid = size_bytes <= 1024
                reconciliation = None
                if output_invalid:
                    reconciliation = {
                        "profile": session_profile, "next_action": "reconcile", "media_id": media_id,
                        "credits_used": spent, "quoted_credits": real_credits,
                    }
                    if workflow_id:
                        reconciliation["workflow_id"] = workflow_id
                gov.record_event(
                    job_mode,
                    ep,
                    sid,
                    spent,
                    "OUTPUT_INVALID" if output_invalid else "OK",
                    EXIT_UNCERTAIN_IN_FLIGHT if output_invalid else 0,
                    model=j["model_alias"],
                    recaptcha_tokens=1,
                    submit_start_ts=submit_start_ts,
                    submit_tokens=1,
                    upload_tokens=upload_tokens,
                    uploads_sent=ok_uploads_sent,
                    upload_uncertain=ok_upload_uncertain,
                    chrome_launch=chrome_launch,
                    session_mode=seg_session_mode,
                    chrome_launch_id=session.get("chrome_launch_id", ""),
                    input_image_hashes=job_img_hashes,
                    request_sent=True,
                    reconciliation=reconciliation,
                )
                if output_invalid:
                    invalid_record = {
                        **reconciliation, "request_sent": True, "out_file": str(out_file),
                        "project_id": eff_pid, "session_mode": seg_session_mode,
                        "upload_tokens": upload_tokens, "uploads_sent": ok_uploads_sent,
                        "upload_uncertain": ok_upload_uncertain,
                    }
                    state["segments"][sid] = {
                        **invalid_record, "status": "IN_FLIGHT_UNCERTAIN", "failed_at": iso_now(),
                        "error": f"输出文件缺失或异常过小: {out_file}",
                    }
                    _save_state(state_path, state)
                    append_jsonl(log_path, {"event": "OUTPUT_INVALID", "segment_id": sid, **invalid_record})
                    _refresh_dashboard(plan, state, gov, policy, progress_md)
                    print(f"[{sid}] 输出文件校验失败，已停机: {out_file}", file=sys.stderr)
                    return EXIT_UNCERTAIN_IN_FLIGHT
                session_credits += spent
                done_seg_state: dict[str, Any] = {
                    "status": "DONE",
                    "finished_at": iso_now(),
                    "project_id": eff_pid,
                    "media_id": media_id,
                    "out_file": str(out_file),
                    "size_bytes": size_bytes,
                    "credits_used": spent,
                    "quoted_credits": real_credits,
                    "credits_source": "quoted" if real_credits is not None else "estimated",
                    **route_meta,
                    "model": j["model_alias"],
                    "subcmd": j["subcmd"],
                    "wave_id": cur_wave,
                    "profile": session_profile,
                    "upload_tokens": upload_tokens,
                    "uploads_sent": ok_uploads_sent,
                    "upload_uncertain": ok_upload_uncertain,
                    "session_mode": seg_session_mode,
                    "input_hashes": j.get("input_hashes") or {},
                }
                if workflow_id:
                    done_seg_state["workflow_id"] = workflow_id
                state["segments"][sid] = done_seg_state
                _save_state(state_path, state)
                if eff_pid:
                    record_segment_project(
                        project_index,
                        sid,
                        project_id=eff_pid,
                        media_id=media_id,
                        status="DONE",
                        increment_submitted=True,
                    )
                if up_recs:
                    record_upload_entries(project_index, up_recs, project_id=eff_pid, segment_id=sid)
                save_project_index(index_path, project_index)
                append_jsonl(
                    log_path,
                    {
                        "event": "SUBMIT_DONE",
                        "upload_tokens": upload_tokens,
                        "uploads_sent": ok_uploads_sent,
                        "upload_uncertain": ok_upload_uncertain,
                        "segment_id": sid,
                        "project_id": eff_pid,
                        "media_id": media_id,
                        "credits": spent,
                        "size_bytes": size_bytes,
                        "session_mode": seg_session_mode,
                    },
                )
                _refresh_dashboard(plan, state, gov, policy, progress_md)
                completed.append(sid)
                prev_wave = cur_wave
                prev_job_mode = job_mode
        finally:
            if active_worker is not None:
                active_worker.close(force_stop=False)
                active_worker = None

        print(json.dumps({
            "ok": True,
            "episode": ep,
            "session_mode": "daemon" if daemon_running_flag else effective_mode,
            "completed_in_this_run": completed,
            "session_credits_spent": round(session_credits, 2),
            "progress_md": str(progress_md),
            "traffic": gov.summarize(policy),
        }, ensure_ascii=False, indent=2))
    return EXIT_OK


def _probe_video_media(path: Path) -> dict[str, Any]:
    """使用 ffprobe 严格探测视频尺寸、时长、视频流与音轨状态。"""
    p = Path(path)
    if not p.is_file():
        return {
            "size_bytes": 0,
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "has_video": False,
            "has_audio": False,
            "valid": False,
        }
    size_bytes = p.stat().st_size
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return {
            "size_bytes": size_bytes,
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "has_video": False,
            "has_audio": False,
            "valid": False,
            "ffprobe_missing": True,
        }
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(p),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if res.returncode != 0:
            return {
                "size_bytes": size_bytes,
                "width": 0,
                "height": 0,
                "duration_sec": 0.0,
                "has_video": False,
                "has_audio": False,
                "valid": False,
            }
        data = json.loads(res.stdout or "{}") or {}
        streams = data.get("streams") or []
        fmt = data.get("format") or {}
        v_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"]
        a_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
        has_video = len(v_streams) > 0
        has_audio = len(a_streams) > 0
        width = int(v_streams[0].get("width") or 0) if v_streams else 0
        height = int(v_streams[0].get("height") or 0) if v_streams else 0
        dur_raw = fmt.get("duration")
        v_dur_raw = v_streams[0].get("duration") if v_streams else None
        if dur_raw is None and v_dur_raw is not None:
            dur_raw = v_dur_raw
        try:
            duration_sec = float(dur_raw) if dur_raw is not None else 0.0
        except (TypeError, ValueError):
            duration_sec = 0.0
        try:
            video_duration_sec = float(v_dur_raw) if v_dur_raw is not None else 0.0
        except (TypeError, ValueError):
            video_duration_sec = 0.0
        valid = bool(size_bytes > 0 and has_video and width > 0 and height > 0)
        return {
            "size_bytes": size_bytes,
            "width": width,
            "height": height,
            "duration_sec": duration_sec,
            "video_duration_sec": video_duration_sec,
            "has_video": has_video,
            "has_audio": has_audio,
            "valid": valid,
        }
    except Exception:
        return {
            "size_bytes": size_bytes,
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "has_video": False,
            "has_audio": False,
            "valid": False,
        }


def _probe_video_dimensions(mp4_path: Path) -> tuple[int, int]:
    info = _probe_video_media(mp4_path)
    if not info.get("valid"):
        return 0, 0
    return int(info.get("width") or 0), int(info.get("height") or 0)


def _validate_upscaled_media(
    tmp_mp4: Path,
    *,
    scale: str,
    orig_media: dict[str, Any],
    skip_media_probe: bool,
    worker_mock_ipc: bool,
) -> tuple[bool, dict[str, Any], str]:
    """在覆盖原始 720p 前校验超分产物大小、分辨率与音轨保留。"""
    if not tmp_mp4.is_file() or tmp_mp4.stat().st_size <= 1024:
        sz = tmp_mp4.stat().st_size if tmp_mp4.is_file() else 0
        return False, {"size_bytes": sz}, f"超分产物缺失或异常过小 (size={sz})"

    if skip_media_probe:
        return True, {
            "size_bytes": tmp_mp4.stat().st_size,
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "has_video": True,
            "has_audio": bool(orig_media.get("has_audio", False)),
            "valid": True,
        }, ""

    up_media = _probe_video_media(tmp_mp4)
    if worker_mock_ipc and up_media.get("ffprobe_missing"):
        return True, up_media, ""

    if not up_media.get("valid") or not up_media.get("has_video"):
        return False, up_media, "ffprobe 校验失败：超分产物无效或缺失视频流"

    w = int(up_media.get("width") or 0)
    h = int(up_media.get("height") or 0)
    sc = str(scale or "").strip().lower()
    if sc == "1080p" and not (min(w, h) >= 1080 or max(w, h) >= 1920):
        return False, up_media, f"1080p 分辨率校验未通过：实测 {w}x{h}（要求短边>=1080 或长边>=1920）"
    if sc == "4k" and not (min(w, h) >= 2160 or max(w, h) >= 3840):
        return False, up_media, f"4K 分辨率校验未通过：实测 {w}x{h}（要求短边>=2160 或长边>=3840）"

    orig_duration = float(orig_media.get("duration_sec") or 0.0)
    result_duration = float(up_media.get("duration_sec") or 0.0)
    if orig_duration <= 0 or result_duration <= 0 or abs(result_duration - orig_duration) > 0.15:
        return False, up_media, f"时长校验未通过：原片 {orig_duration:.3f}s，超分 {result_duration:.3f}s"
    if orig_media.get("has_audio") is True and up_media.get("has_audio") is not True:
        return False, up_media, "音轨校验未通过：源视频包含音频流，但超分产物丢失音轨"

    return True, up_media, ""


def cmd_upscale(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(getattr(args, "gflow_bin", ""))
    if _explicit_cold_block(args, gflow_bin):
        return EXIT_HARD_BLOCK

    if args.scale not in ("1080p", "4k"):
        print("MP4 覆盖只支持 1080p 和 4k", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    if int(args.batch_size) > 5:
        print("错误：upscale 强制限制 --batch-size <= 5 以防止触碰 Flow 流量顶端。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    worker_mock_ipc = bool(getattr(args, "worker_mock_ipc", False))

    paths = resolve_episode_paths(Path(args.project_root), args.episode)
    ep = str(paths["episode"])
    state_path = Path(paths["state_path"])
    log_path = Path(paths["log_path"])
    progress_md = Path(paths["progress_md_path"])
    plan_path = Path(paths["plan_path"])
    plan = load_json_safe(plan_path, default={}) or {}
    plan_digest = canonical_json_digest(plan)
    state = _load_state(state_path)
    index_path = Path(paths["project_index_path"])
    project_index = load_project_index(index_path, episode=ep, project_root=str(paths["project_root"]))
    sync_index_from_state(project_index, state, plan=plan)
    policy = _make_policy(args)

    seg_filter = {normalize_seg_id(s) for s in args.segments.split(",") if s.strip()} if args.segments else set()
    all_matched: list[tuple[str, dict[str, Any]]] = []
    for sid, info in sorted((state.get("segments") or {}).items()):
        if info.get("status") != "DONE":
            continue
        if not info.get("media_id"):
            continue
        if seg_filter and normalize_seg_id(sid) not in seg_filter:
            continue
        all_matched.append((sid, info))
    uncertain = [sid for sid, info in all_matched if info.get("upscale_status") == "IN_FLIGHT_UNCERTAIN"]
    if uncertain and not getattr(args, "retry_uncertain", False):
        print(f"超分结果待核对，停止重选：{uncertain}", file=sys.stderr)
        return EXIT_UNCERTAIN_IN_FLIGHT
    batch_limit = max(1, int(args.batch_size))
    targets = all_matched[:batch_limit]
    remaining_requested = [s for s, _ in all_matched[batch_limit:]]

    jobs_by_id = {j["segment_id"]: j for j in plan.get("jobs") or [] if j.get("segment_id")}
    try:
        req_profile = _resolve_session_profile(
            str(getattr(args, "profile", "") or "").strip(),
            (str(info.get("profile") or "").strip() or _extract_job_profile(jobs_by_id.get(sid, {}))
             for sid, info in targets),
        )
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    if args.dry_run:
        payload: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "scale": args.scale,
            "session_mode": getattr(args, "session_mode", "auto"),
            "normalized_segments_filter": sorted(seg_filter),
            "targets": [s for s, _ in targets],
            "target_details": [
                {
                    "segment_id": s,
                    "media_id": str(info.get("media_id") or ""),
                    "project_id": resolve_segment_project_id(
                        project_index,
                        s,
                        seg_state=info,
                        state=state,
                        explicit_project_id=args.project_id,
                    ),
                }
                for s, info in targets
            ],
            "remaining_requested_segments": remaining_requested,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not targets:
        print(json.dumps({"ok": True, "message": "无待超分片段（仅对状态为 DONE 且含 media_id 的片段超分）"}, ensure_ascii=False))
        return EXIT_OK

    gov = _get_governor(args, profile=req_profile)
    skip_media_probe = bool(getattr(args, "skip_media_probe", False))
    done_list: list[str] = []
    rejected_duration: list[str] = []

    with flow_state_locks(_flow_lock_path(args, gov, profile=req_profile), state_path):
        try:
            latest_plan = load_json_safe(plan_path, default={}) or {}
        except (OSError, ValueError):
            latest_plan = None
        if not isinstance(latest_plan, dict) or canonical_json_digest(latest_plan) != plan_digest:
            print(
                f"检测到计划文件 {plan_path} 在获取状态锁前已变更，请重新核对超分目标与账号配置后再运行。",
                file=sys.stderr,
            )
            return EXIT_VALIDATION_ERROR
        state = _load_state(state_path)
        segments = state["segments"]
        # 保留调用者选中的批次范围，从锁内快照取得实际写入的对象。
        targets = [
            (sid, segments[sid]) for sid, _ in targets
            if (segments.get(sid) or {}).get("status") == "DONE" and segments[sid].get("media_id")
        ]
        if not targets:
            return EXIT_OK
        if not getattr(args, "retry_uncertain", False) and any(
            info.get("upscale_status") == "IN_FLIGHT_UNCERTAIN" for _, info in targets
        ):
            print("所选片段的超分状态已变为待核对，停止执行。", file=sys.stderr)
            return EXIT_UNCERTAIN_IN_FLIGHT
        try:
            current_profile = _resolve_session_profile(
                req_profile, (str(info.get("profile") or "").strip() or _extract_job_profile(jobs_by_id.get(sid, {}))
                              for sid, info in targets),
            )
            if current_profile != req_profile:
                raise ValueError("超分片段的归档账号已变更，请重新选择片段。")
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        project_index = load_project_index(index_path, episode=ep, project_root=str(paths["project_root"]))
        sync_index_from_state(project_index, state, plan=plan)
        if (blocked := gov.network_block()) is not None:
            print(blocked[1], file=sys.stderr)
            return blocked[0]
        try:
            mode = _select_session_mode(args, gflow_bin, None, "upscale_video")
            daemon_info = _job_daemon_probe(args, gov, profile=req_profile) if mode != "cold" else None
            eff_mode = _select_session_mode(args, gflow_bin, daemon_info, "upscale_video")
        except VideoWarmSessionStartupError as exc:
            print(exc, file=sys.stderr)
            return exc.exit_code
        active_worker: VideoWarmSessionClient | VideoDaemonSessionClient | None = None

        try:
            submitted_any = False
            for idx, (sid, info) in enumerate(targets):
                target_file = Path(info["out_file"])
                if not skip_media_probe:
                    orig_media = _probe_video_media(target_file)
                    if not orig_media.get("valid") or float(orig_media.get("duration_sec") or 0.0) <= 0:
                        print(f"[{sid}] 原片或时长无效，停止超分", file=sys.stderr)
                        return EXIT_VALIDATION_ERROR
                    v_dur = float(orig_media.get("video_duration_sec") or 0.0)
                    fmt_dur = float(orig_media.get("duration_sec") or 0.0)
                    # Flow 15s 片段视频轨精确 15.000s，但 AAC 帧对齐常使容器 format.duration 为 15.04s（实测服务端原生支持）
                    # 优先按视频轨时长校验 <=15.05s；未提供视频轨时长时按容器时长保留 0.10s AAC 封装容差。
                    eff_dur = v_dur if v_dur > 0 else fmt_dur
                    dur_limit = 15.05 if v_dur > 0 else 15.10
                    if eff_dur > dur_limit:
                        reason_dur = "源视频时长超过 15s，Flow 1080p 超分必报 400"
                        info["status"] = "UPSCALE_REJECTED_DURATION"
                        info["upscale_error"] = reason_dur
                        info["duration_sec"] = orig_media.get("duration_sec")
                        _save_state(state_path, state)
                        append_jsonl(
                            log_path,
                            {
                                "event": "UPSCALE_REJECTED_DURATION",
                                "segment_id": sid,
                                "duration_sec": orig_media.get("duration_sec"),
                                "video_duration_sec": v_dur if v_dur > 0 else None,
                                "reason": reason_dur,
                            },
                        )
                        if plan:
                            _refresh_dashboard(plan, state, gov, policy, progress_md)
                        rejected_duration.append(sid)
                        print(f"[{sid}] {reason_dur} (duration={orig_media.get('duration_sec')}s, video_duration={v_dur}s)，已拒绝提交。", file=sys.stderr)
                        continue
                else:
                    orig_media = {
                        "size_bytes": target_file.stat().st_size if target_file.is_file() else 0,
                        "width": 0,
                        "height": 0,
                        "duration_sec": 0.0,
                        "has_video": False,
                        "has_audio": False,
                        "valid": False,
                    }

                if idx > 0 and submitted_any:
                    summary = gov.summarize(policy)
                    eff_min_gap = float(summary.get("effective_min_gap_sec", policy.min_gap_sec))
                    lo = max(float(args.cooldown_min), eff_min_gap)
                    hi = max(float(args.cooldown_max), eff_min_gap)
                    if summary.get("recent_waf_recovery") or (
                        bool(getattr(policy, "apply_peak_slowdown", False)) and summary.get("is_peak_hours")
                    ):
                        lo = max(lo, 80.0)
                        hi = max(hi, 110.0)
                    sleep_s = random.uniform(min(lo, hi), max(lo, hi))
                    if sleep_s > 0:
                        time.sleep(sleep_s)

                ok, wait_s, reason, code = gov.check_pre_submit(0.0, 0.0, policy, action="upscale")
                if not ok:
                    print(reason, file=sys.stderr)
                    return code
                if wait_s > 0:
                    time.sleep(wait_s)

                submitted_any = True
                seg_pid = resolve_segment_project_id(
                    project_index,
                    sid,
                    seg_state=info,
                    state=state,
                    explicit_project_id=args.project_id,
                )
                if eff_mode != "cold" and active_worker is None:
                    try:
                        active_worker = _start_job_session(
                            args, eff_mode, gflow_bin, gov, policy, "upscale_video",
                            target_file.parent, profile=req_profile, warm_engine="playwright",
                        )
                    except VideoWarmSessionStartupError as exc:
                        print(exc, file=sys.stderr)
                        return exc.exit_code

                submit_start_ts = time.time()
                session = _session_telemetry(active_worker, eff_mode)
                seg_session_mode = session["session_mode"]
                chrome_launch = session["chrome_launch"]
                check_health = active_worker is not None and not chrome_launch

                info.update(upscale_status="IN_FLIGHT_UNCERTAIN", upscale_scale_requested=args.scale, upscale_started_at=iso_now())
                _save_state(state_path, state)
                with tempfile.TemporaryDirectory(prefix=f"gflow_up_{sid}_", dir=str(target_file.parent)) as tmp_dir:
                    tmp_out_path = Path(tmp_dir) / target_file.name
                    worker_result: dict[str, Any] = {}
                    stdout = stderr = ""
                    try:
                        up_dispatch_lock_path = resolve_global_dispatch_lock_path(_flow_lock_path(args, gov, profile=req_profile))
                        with GlobalDispatchLock(
                            up_dispatch_lock_path,
                            profile=req_profile,
                            action="upscale",
                            job_id=sid,
                        ):
                            submit_start_ts = time.time()
                            if active_worker is not None:
                                worker_result = active_worker.upscale_video({
                                    "job_id": sid, "media_id": str(info["media_id"]),
                                    "project_id": seg_pid, "scale": args.scale,
                                    "output_file": str(tmp_out_path), "out_dir": str(tmp_dir),
                                    "check_health": check_health, "profile": req_profile,
                                    "recent_waf_recovery": bool(gov.summarize(policy).get("recent_waf_recovery")),
                                }, timeout=float(args.timeout))
                                rc = int(worker_result.get("exit_code") or (0 if worker_result.get("ok") else 1))
                                stdout = str(worker_result.get("stdout") or "")
                                stderr = str(worker_result.get("stderr") or worker_result.get("error_detail") or "")
                            else:
                                uargs = [
                                    "video", "upscale", str(info["media_id"]), "--scale", args.scale,
                                    "--out", tmp_dir, "--browser-visibility", "headed", "--json",
                                ]
                                if seg_pid:
                                    uargs.extend(["--project", seg_pid])
                                if req_profile:
                                    uargs.extend(["--profile", req_profile])
                                result = _run_gflow(gflow_bin, uargs, timeout=args.timeout,
                                                    extra_env={"GFLOW_CLI_BROWSER_ENGINE": args.browser_engine})
                                rc, stdout, stderr = result.returncode, result.stdout, result.stderr
                    except subprocess.TimeoutExpired:
                        rc, stderr = 124, "Flow 视频超分超时，结果待对账"
                    if rc == 0:
                        try:
                            if active_worker is not None:
                                tmp_mp4 = validate_upscale_local_file(
                                    str(worker_result.get("output_file") or ""), tmp_dir, (".mp4",),
                                )
                            else:
                                tmp_mp4 = verified_upscale_path(
                                    stdout, tmp_dir, str(info["media_id"]), args.scale, (".mp4",),
                                    project_id=seg_pid,
                                )
                        except (ValueError, OSError) as exc:
                            rc, stderr = 1, str(exc)
                            worker_result.update(request_sent=True, next_action="reconcile")
                    if rc:
                        failure = decode_gflow_failure(rc, stdout, stderr, worker_result)
                        waf = is_waf_failure(rc, stdout, stderr, worker_result)
                        cat, msg = classify_gflow_failure(rc, stdout, stderr, worker_result)
                        local = is_local_pre_submit_failure(rc, failure["request_sent"])
                        reconcile = needs_reconciliation(failure)
                        info.update(
                            upscale_status="IN_FLIGHT_UNCERTAIN" if reconcile else "FAILED",
                            upscale_error=stderr or msg, upscale_request_sent=failure["request_sent"],
                            upscale_exit_code=rc, upscale_next_action=failure.get("next_action"),
                        )
                        _save_state(state_path, state)
                        gov.record_event(
                            "upscale", ep, sid, 0.0, cat, rc,
                            recaptcha_tokens=0 if local else 1, submit_start_ts=submit_start_ts,
                            submit_tokens=0 if local else 1, chrome_launch=chrome_launch,
                            request_sent=failure["request_sent"],
                            session_mode=seg_session_mode, is_waf=waf,
                            chrome_launch_id=session.get("chrome_launch_id", ""),
                        )
                        if active_worker is not None and (waf or worker_result.get("session_dead") or rc == 124):
                            active_worker.close(force_stop=True)
                            active_worker = None
                        append_jsonl(log_path, {
                            "event": "UPSCALE_FAIL", "segment_id": sid, "project_id": seg_pid,
                            "category": cat, "exit_code": rc, "session_mode": seg_session_mode,
                            "stdout_tail": stdout[-1200:], "stderr_tail": stderr[-1200:],
                        })
                        print(f"[{sid}] 超分失败（保留原片）：{msg}\n{stderr[-400:]}", file=sys.stderr)
                        if cat == "AUTH_OR_CAPTCHA":
                            gov.trip_breaker(msg, requires_manual_reset=True, is_waf=waf, policy=policy)
                            return EXIT_AUTH_OR_CAPTCHA
                        if cat == "RATE_LIMIT_OR_QUOTA":
                            _trip_video_rate_limit_breaker(gov, policy, msg, stdout, stderr)
                            return EXIT_TRAFFIC_CAP
                        return EXIT_UNCERTAIN_IN_FLIGHT if reconcile else rc

                    val_ok, up_media, val_err = _validate_upscaled_media(
                        tmp_mp4,
                        scale=args.scale,
                        orig_media=orig_media,
                        skip_media_probe=skip_media_probe,
                        worker_mock_ipc=worker_mock_ipc,
                    )
                    if not val_ok:
                        info.update(upscale_status="IN_FLIGHT_UNCERTAIN", upscale_error=val_err, upscale_request_sent=True)
                        _save_state(state_path, state)
                        inspect_path = ""
                        if tmp_mp4.is_file():
                            inspect_dst = target_file.parent / f".failed_upscale_{sid}_{int(time.time())}.mp4"
                            with contextlib.suppress(OSError):
                                shutil.copy2(str(tmp_mp4), str(inspect_dst))
                                inspect_path = str(inspect_dst)
                        gov.record_event(
                            "upscale",
                            ep,
                            sid,
                            0.0,
                            "OTHER_ERROR",
                            1,
                            recaptcha_tokens=1,
                            submit_start_ts=submit_start_ts,
                            submit_tokens=1,
                            upload_tokens=0,
                            chrome_launch=chrome_launch,
                            session_mode=seg_session_mode,
                            chrome_launch_id=session.get("chrome_launch_id", ""),
                        )
                        append_jsonl(
                            log_path,
                            {
                                "event": "UPSCALE_VALIDATION_FAIL",
                                "segment_id": sid,
                                "project_id": seg_pid,
                                "scale": args.scale,
                                "reason": val_err,
                                "inspect_file": inspect_path,
                                "session_mode": seg_session_mode,
                            },
                        )
                        print(
                            f"[{sid}] 超分产物校验失败（已保留原始 720p 未覆盖）: {val_err}"
                            + (f" | 保留待检文件: {inspect_path}" if inspect_path else ""),
                            file=sys.stderr,
                        )
                        return EXIT_UNCERTAIN_IN_FLIGHT

                    if target_file.is_file() and target_file.stat().st_size > 0:
                        backup_dir = target_file.parent.parent / "原始生成视频_720p备份"
                        backup_file = backup_dir / target_file.name
                        if not backup_file.exists():
                            backup_dir.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(str(target_file), str(backup_file))
                        info["proxy_720p_backup"] = str(backup_file)

                    shutil.move(str(tmp_mp4), str(target_file))

                uw = int(up_media.get("width") or 0)
                uh = int(up_media.get("height") or 0)
                if uw <= 0 or uh <= 0:
                    uw, uh = _probe_video_dimensions(target_file)
                info["status"] = "UPSCALED"
                info["upscale_status"] = "DONE"
                info.pop("upscale_error", None)
                info["upscale_request_sent"] = True
                info["upscaled_scale"] = args.scale
                info["upscaled_at"] = iso_now()
                info["size_bytes"] = target_file.stat().st_size
                info["upscaled_has_audio"] = bool(up_media.get("has_audio", False))
                if seg_pid:
                    info["project_id"] = seg_pid
                if uw > 0 and uh > 0:
                    info["upscaled_width"] = uw
                    info["upscaled_height"] = uh
                _save_state(state_path, state)
                if seg_pid:
                    record_segment_project(
                        project_index,
                        sid,
                        project_id=seg_pid,
                        media_id=str(info.get("media_id") or ""),
                        status="UPSCALED",
                        increment_submitted=False,
                    )
                    save_project_index(index_path, project_index)
                gov.record_event(
                    "upscale",
                    ep,
                    sid,
                    0.0,
                    "OK",
                    0,
                    recaptcha_tokens=1,
                    submit_start_ts=submit_start_ts,
                    submit_tokens=1,
                    upload_tokens=0,
                    chrome_launch=chrome_launch,
                    session_mode=seg_session_mode,
                    chrome_launch_id=session.get("chrome_launch_id", ""),
                )
                append_jsonl(
                    log_path,
                    {
                        "event": "UPSCALE_DONE",
                        "segment_id": sid,
                        "project_id": seg_pid,
                        "scale": args.scale,
                        "size_bytes": info["size_bytes"],
                        "width": uw,
                        "height": uh,
                        "has_audio": info["upscaled_has_audio"],
                        "session_mode": seg_session_mode,
                    },
                )
                if plan:
                    _refresh_dashboard(plan, state, gov, policy, progress_md)
                done_list.append(sid)
        finally:
            if active_worker is not None:
                active_worker.close(force_stop=False)
                active_worker = None

    out_summary = {
        "ok": len(rejected_duration) == 0,
        "upscaled": done_list,
        "rejected_duration": rejected_duration,
        "scale": args.scale,
        "session_mode": eff_mode,
        "scale_note": "1080p 为 Flow 0 积分原生 1K 替换（推荐在 720p 代理时间线定稿后执行）",
        "remaining_requested_segments": remaining_requested,
        "daemon_stopped_for_profile_lock": False,
    }
    print(json.dumps(out_summary, ensure_ascii=False, indent=2))
    return EXIT_VALIDATION_ERROR if rejected_duration else EXIT_OK


def _windows_job_blocks_background_daemon() -> dict[str, Any]:
    """检测当前进程是否处于禁止脱离且退出即强杀子进程的 Windows Job Object 中（零子进程、零网络开销）。"""
    if os.name != "nt":
        return {"in_job": False, "kill_on_close": False, "breakaway_ok": True, "blocks_detached": False}
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                (n, ctypes.c_uint64)
                for n in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wt.DWORD),
                ("SchedulingClass", wt.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.QueryInformationJobObject.argtypes = [
            wt.HANDLE,
            wt.INT,
            wt.LPVOID,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
        ]
        k32.QueryInformationJobObject.restype = wt.BOOL

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        ret_len = wt.DWORD(0)
        ok = bool(
            k32.QueryInformationJobObject(
                None,
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
                ctypes.byref(ret_len),
            )
        )
        if not ok:
            return {"in_job": False, "kill_on_close": False, "breakaway_ok": True, "blocks_detached": False}
        flags = int(info.BasicLimitInformation.LimitFlags)
        kill_on_close = bool(flags & 0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        breakaway_ok = bool(flags & (0x0800 | 0x1000))  # BREAKAWAY_OK | SILENT_BREAKAWAY_OK
        return {
            "in_job": True,
            "limit_flags": flags,
            "kill_on_close": kill_on_close,
            "breakaway_ok": breakaway_ok,
            "blocks_detached": bool(kill_on_close and not breakaway_ok),
        }
    except Exception:
        return {"in_job": False, "kill_on_close": False, "breakaway_ok": True, "blocks_detached": False}


def cmd_daemon_start(args: argparse.Namespace) -> int:
    profile = _cli_or_default_profile(args)
    engine = str(getattr(args, "engine", "") or getattr(args, "browser_engine", "auto") or "auto").strip()
    governor = _get_governor(args, profile=profile)
    state_path = _resolve_daemon_state_path(profile, getattr(args, "daemon_state_file", ""), governor=governor)
    worker_mock_ipc = bool(getattr(args, "worker_mock_ipc", False))
    allow_non_breakaway = bool(getattr(args, "allow_non_breakaway", False))
    worker_script = SCRIPT_DIR / "flow_video_worker.py"

    try:
        with SingleFlightLock(_flow_lock_path(args, governor, profile=profile)):
            if (blocked := governor.network_block()) is not None:
                raise VideoWarmSessionStartupError(blocked[1], blocked[0])
            existing = probe_video_daemon(
                state_path, profile=profile, engine=engine, mock_ipc=worker_mock_ipc, governor=governor,
            )
            if existing and existing.get("healthy"):
                info = {**existing, "ok": True, "already_running": True,
                        "log_file": str(_resolve_daemon_log_path(profile, state_path))}
            else:
                if not worker_mock_ipc and not allow_non_breakaway:
                    job_guard = _windows_job_blocks_background_daemon()
                    if job_guard.get("blocks_detached"):
                        raise VideoWarmSessionStartupError(
                            "宿主 Windows Job Object 已启用 KILL_ON_JOB_CLOSE 且禁止进程脱离（BREAKAWAY_OK=False），"
                            "已拒绝在启动 Chrome 前执行 'daemon start'（零冷启消耗），避免命令退出瞬间杀掉 Chrome 并引发短时连启 403；"
                            "请改用 'daemon serve'（在独立终端或 IsDaemon=true 后台服务中常驻托管）。",
                            EXIT_HARD_BLOCK,
                        )
                gflow_bin = find_gflow_bin(getattr(args, "gflow_bin", ""))
                py = _worker_python(args, gflow_bin, worker_script)
                if not py:
                    raise VideoWarmSessionStartupError(_SESSION_FIX, EXIT_HARD_BLOCK)
                info = start_video_daemon(
                    py, worker_script, profile=profile, engine=engine, state_path=state_path,
                    idle_timeout_sec=float(args.idle_timeout_sec), governor=governor, policy=_make_policy(args),
                    mock_ipc=worker_mock_ipc, startup_timeout=float(args.startup_timeout),
                    out_dir=args.out_dir, page_max_mints=args.page_max_mints, page_max_age_sec=args.page_max_age_sec,
                )
    except OSError as exc:
        print(f"{exc} {_SESSION_FIX}", file=sys.stderr)
        return EXIT_HARD_BLOCK
    except VideoWarmSessionStartupError as exc:
        detail = f"{exc} {_SESSION_FIX}" if exc.exit_code == EXIT_HARD_BLOCK else str(exc)
        print(json.dumps({"ok": False, "error": detail, "exit_code": exc.exit_code, "stderr": exc.stderr},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return exc.exit_code or 1

    safe_info = {k: v for k, v in info.items() if k != "token"}
    print(json.dumps(safe_info, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_daemon_serve(args: argparse.Namespace) -> int:
    """前台托管共享热会话 daemon（供独立终端或 IsDaemon=true 后台服务长期常驻，启动就绪后释放单飞锁）。"""
    profile = _cli_or_default_profile(args)
    engine = str(getattr(args, "engine", "") or getattr(args, "browser_engine", "auto") or "auto").strip()
    governor = _get_governor(args, profile=profile)
    state_path = _resolve_daemon_state_path(profile, getattr(args, "daemon_state_file", ""), governor=governor)
    worker_mock_ipc = bool(getattr(args, "worker_mock_ipc", False))
    worker_script = SCRIPT_DIR / "flow_video_worker.py"

    proc: subprocess.Popen[Any] | None = None
    info: dict[str, Any] = {}
    try:
        with SingleFlightLock(_flow_lock_path(args, governor, profile=profile)):
            if (blocked := governor.network_block()) is not None:
                raise VideoWarmSessionStartupError(blocked[1], blocked[0])
            existing = probe_video_daemon(
                state_path, profile=profile, engine=engine, mock_ipc=worker_mock_ipc, governor=governor,
            )
            if existing and existing.get("healthy"):
                info = {
                    **existing,
                    "ok": True,
                    "already_running": True,
                    "foreground": False,
                    "log_file": str(_resolve_daemon_log_path(profile, state_path)),
                }
            else:
                gflow_bin = find_gflow_bin(getattr(args, "gflow_bin", ""))
                py = _worker_python(args, gflow_bin, worker_script)
                if not py:
                    raise VideoWarmSessionStartupError(_SESSION_FIX, EXIT_HARD_BLOCK)
                proc, info = _launch_video_daemon(
                    py, worker_script, profile=profile, engine=engine, state_path=state_path,
                    idle_timeout_sec=float(args.idle_timeout_sec), governor=governor, policy=_make_policy(args),
                    mock_ipc=worker_mock_ipc, startup_timeout=float(args.startup_timeout),
                    out_dir=args.out_dir, page_max_mints=args.page_max_mints, page_max_age_sec=args.page_max_age_sec,
                    allow_breakaway=False,
                )
                info["foreground"] = proc is not None
    except OSError as exc:
        print(f"{exc} {_SESSION_FIX}", file=sys.stderr)
        return EXIT_HARD_BLOCK
    except VideoWarmSessionStartupError as exc:
        detail = f"{exc} {_SESSION_FIX}" if exc.exit_code == EXIT_HARD_BLOCK else str(exc)
        print(json.dumps({"ok": False, "error": detail, "exit_code": exc.exit_code, "stderr": exc.stderr},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return exc.exit_code or 1

    safe_info = {k: v for k, v in info.items() if k != "token"}
    print(json.dumps(safe_info, ensure_ascii=False), flush=True)
    if proc is None:
        return EXIT_OK

    stop_requested = threading.Event()
    prev_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _on_stop_signal(_signum: int, _frame: Any) -> None:
            stop_requested.set()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig_num = getattr(signal, sig_name, None)
            if sig_num is not None:
                with contextlib.suppress(ValueError, OSError):
                    prev_handlers[sig_num] = signal.signal(sig_num, _on_stop_signal)

    def _stop_managed_proc() -> int:
        stop_res = stop_video_daemon(
            state_path,
            timeout_sec=15.0,
            proc=proc,
            expected_pid=int(getattr(proc, "pid", 0) or 0),
            expected_token=str(info.get("token") or ""),
            expected_launch_id=str(info.get("chrome_launch_id") or ""),
        )
        if proc.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)
        if not (isinstance(stop_res, dict) and stop_res.get("ok") and stop_res.get("stopped")) or proc.poll() is None:
            err = (stop_res.get("error") if isinstance(stop_res, dict) else "") or "前台托管 daemon 关停未确认"
            print(f"[Flow daemon serve 关停失败] {err}", file=sys.stderr)
            return EXIT_HARD_BLOCK
        return EXIT_OK

    rc = EXIT_OK
    try:
        while True:
            if stop_requested.is_set():
                rc = _stop_managed_proc()
                break
            try:
                rc = int(proc.wait(timeout=0.5))
                break
            except subprocess.TimeoutExpired:
                continue
    except KeyboardInterrupt:
        rc = _stop_managed_proc()
    finally:
        for sig_num, handler in prev_handlers.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig_num, handler)
    return rc


def cmd_daemon_status(args: argparse.Namespace) -> int:
    profile = _cli_or_default_profile(args)
    governor = _get_governor(args, profile=profile)
    state_path = _resolve_daemon_state_path(profile, getattr(args, "daemon_state_file", ""), governor=governor)
    if (blocked := governor.network_block()) is not None:
        print(json.dumps({"ok": False, "skip_reason": "breaker", "error": blocked[1]}, ensure_ascii=False))
        return blocked[0]
    info = probe_video_daemon(state_path, profile=profile, governor=governor)
    if info and not info["healthy"]:
        print(json.dumps({"ok": False, "detail": info["detail"]}, ensure_ascii=False))
        return EXIT_HARD_BLOCK
    if info:
        safe_info = {k: v for k, v in info.items() if k != "token"}
        print(json.dumps({"ok": True, **safe_info}, ensure_ascii=False, indent=2))
    else:
        print(
            json.dumps(
                {
                    "ok": True,
                    "alive": False,
                    "healthy": False,
                    "profile": profile,
                    "state_file": str(state_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return EXIT_OK


def cmd_daemon_stop(args: argparse.Namespace) -> int:
    profile = _cli_or_default_profile(args)
    governor = _get_governor(args, profile=profile)
    state_path = _resolve_daemon_state_path(profile, getattr(args, "daemon_state_file", ""), governor=governor)
    res = stop_video_daemon(state_path, timeout_sec=float(getattr(args, "timeout", 20.0) or 20.0))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_OK if res.get("stopped") else 1


def _shared_policy_options(args) -> dict[str, Any]:
    return dict(
        cross_modal_cooldown_sec=getattr(args, "cross_modal_cooldown_sec", 900.0),
        max_chrome_launches_15m=getattr(args, "max_chrome_launches_15m", 2),
        max_chrome_launches_day=getattr(args, "max_chrome_launches_day", 8),
    )


def _add_shared_policy_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cross-modal-cooldown-sec", type=float, default=900.0, help="图像与视频之间的冷却秒数，0 关闭")
    parser.add_argument("--max-chrome-launches-15m", type=int, default=2, help="15 分钟内最多启动 Chrome 次数，0 关闭")
    parser.add_argument("--max-chrome-launches-day", type=int, default=8, help="24 小时内最多启动 Chrome 次数，0 关闭")


def _add_common_policy_args(p: argparse.ArgumentParser) -> None:
    _add_shared_policy_args(p)
    p.add_argument("--gflow-bin", default="", help="显式指定 gflow.exe 路径")
    p.add_argument("--gflow-db", default="", help="只读 gflow.db SQLite 路径（传 none 禁用本地回退预估）")
    p.add_argument("--profile", default="", help="gflow profile 名称")
    p.add_argument(
        "--daemon-state-file",
        default="",
        help="跨波常驻视频热会话状态文件路径（默认 ~/.gemini/gflow_video_daemon_<profile>.json）",
    )
    p.add_argument("--ledger-path", default="", help="滚动流量账本 JSON 路径（默认 ~/.gemini/gflow_traffic_ledger.json）")
    p.add_argument("--min-gap-sec", type=float, default=35.0)
    p.add_argument(
        "--video-s2s-gap-sec",
        type=float,
        default=None,
        help="视频提交到提交（S2S）底线秒数（默认 210s=3m30s，WAF 恢复期自动提至 240s，--min-gap-sec 0 时默认关闭，传 0 显式关闭）",
    )
    p.add_argument(
        "--max-per-hour",
        type=int,
        default=DEFAULT_VIDEO_MAX_PER_HOUR,
        help="默认 12（3波×4条），WAF 60m 恢复期自动降为 6（2波×3条）",
    )
    p.add_argument(
        "--max-per-day",
        type=int,
        default=DEFAULT_VIDEO_MAX_PER_DAY,
        help="可选 24h 防过度视频次数上限（默认 0 关闭；Google Flow 官方无单日视频次数上限，仅短时风控记忆，按需传正数启用保底）",
    )
    p.add_argument("--max-session-credits", type=float, default=120.0)
    p.add_argument(
        "--max-daily-credits",
        type=float,
        default=0.0,
        help="可选 24h 积分预算上限（默认 0 不限制；Google Flow 无单日积分上限）",
    )
    p.add_argument("--min-remaining-credits", type=float, default=100.0)
    p.add_argument("--breaker-cooldown-sec", type=float, default=2100.0)
    p.add_argument("--block-peak", action="store_true", default=False, help="禁止在 Google Flow 全球高峰期 (UTC 14:00-17:00) 提交")
    p.add_argument("--max-recaptcha-10m", type=int, default=8, help="视频+生图+放大合并 10 分钟生成提交令牌硬上限（默认 8）")
    p.add_argument(
        "--char-cooldown-sec",
        type=float,
        default=900.0,
        help="角色建卡后默认静置冷却秒数（默认 900s=15分钟；WAF 60m 恢复期自动翻倍为 1800s=30分钟；设为 0 可关闭）",
    )
    p.add_argument(
        "--video-heat-rest-submits-3h",
        type=int,
        default=None,
        help="视频 3h 连续高热大休触发阈值（默认 12 条，传 0 关闭；自然静置满 35m 自动清零）",
    )
    p.add_argument(
        "--video-new-project-heat-submits-90m",
        type=int,
        default=None,
        help="新建视频 Project 前 90m 高热大休阈值（默认 8 条，低热 0 额外等待，传 0 关闭）",
    )
    p.add_argument(
        "--browser-engine",
        choices=["auto", "playwright"],
        default="auto",
        help="浏览器引擎（auto 沿用 .env/环境变量默认，传 playwright 强制覆盖）",
    )


def _add_plan_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--project-root", required=True)
    p.add_argument("--episode", required=True)
    p.add_argument("--batch-size", type=int, default=4)
    p.add_argument("--allow-large-batch", action="store_true")
    p.add_argument("--as-of-date", default=None)
    p.add_argument("--flow-tier", default="paid", choices=["paid", "free"])
    p.add_argument("--use-characters", action="store_true")
    p.add_argument("--max-credits-per-job", type=int, default=None)
    p.add_argument("--project-id", default="")
    p.add_argument("--project-name", default="")
    p.add_argument("--pass-veo-duration", action="store_true", help="强制向 Veo 系列透传 --duration（默认省略以兼容无时长行账号）")
    p.add_argument("--omit-duration", action="store_true", help="所有模型均省略 --duration，采用 Flow 默认时长")


def _add_daemon_subcommands(sub) -> None:
    p_daemon = sub.add_parser("daemon", help="管理跨波常驻共享热会话 Chrome daemon（start / serve / status / stop）")
    d_sub = p_daemon.add_subparsers(dest="daemon_command", required=True)

    def _add_daemon_launch_args(p_sub: argparse.ArgumentParser) -> None:
        _add_common_policy_args(p_sub)
        p_sub.add_argument("--lock-path", default="", help="显式指定共享单飞锁路径")
        p_sub.add_argument("--engine", default="", choices=["", "auto", "playwright"], help="浏览器引擎覆盖（默认沿用 --browser-engine/auto）")
        p_sub.add_argument("--gflow-python", default="", help="显式指定 gflow 所属 uv/venv Python 路径")
        p_sub.add_argument("--idle-timeout-sec", type=float, default=DAEMON_IDLE_TIMEOUT, help="空闲自动关闭秒数（默认 1500）")
        p_sub.add_argument("--startup-timeout", type=float, default=90.0, help="等待 daemon 启动就绪超时秒数")
        p_sub.add_argument("--out-dir", default=".", help="默认输出目录")
        p_sub.add_argument("--page-max-mints", type=int, default=DAEMON_PAGE_MAX_MINTS, help=f"常驻热会话单页面最多连续提交次数后轮换页面（默认 {DAEMON_PAGE_MAX_MINTS}）")
        p_sub.add_argument("--page-max-age-sec", type=float, default=DAEMON_PAGE_MAX_AGE, help=f"常驻热会话单页面最长存活秒数后轮换页面（默认 {DAEMON_PAGE_MAX_AGE:g}）")
        p_sub.add_argument("--worker-mock-ipc", action="store_true", help=argparse.SUPPRESS)

    p_d_start = d_sub.add_parser("start", help="后台启动跨波常驻共享热会话 daemon")
    _add_daemon_launch_args(p_d_start)
    p_d_start.add_argument("--allow-non-breakaway", action="store_true", help=argparse.SUPPRESS)
    p_d_start.set_defaults(func=cmd_daemon_start)

    p_d_serve = d_sub.add_parser("serve", help="前台常驻托管共享热会话 daemon（供独立终端或 IsDaemon=true 后台任务长期复用）")
    _add_daemon_launch_args(p_d_serve)
    p_d_serve.set_defaults(func=cmd_daemon_serve)

    p_d_status = d_sub.add_parser("status", help="查看常驻共享 daemon 状态")
    _add_common_policy_args(p_d_status)
    p_d_status.set_defaults(func=cmd_daemon_status)

    p_d_stop = d_sub.add_parser("stop", help="优雅关闭常驻共享 daemon")
    _add_common_policy_args(p_d_stop)
    p_d_stop.add_argument("--timeout", type=float, default=20.0, help="等待退出超时秒数")
    p_d_stop.set_defaults(func=cmd_daemon_stop)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="V4.7 Google Flow 分断防限流推流执行器")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检查 gflow/登录态/积分/MCP 注册与限流账本")
    _add_common_policy_args(p_doc)
    doctor_mode = p_doc.add_mutually_exclusive_group()
    doctor_mode.add_argument("--offline", action="store_true", help="只读本地体检（默认）")
    doctor_mode.add_argument("--online", action="store_true", help="过账本门禁后用有头 Chrome 检查认证与积分")
    p_doc.set_defaults(func=cmd_doctor)

    p_plan = sub.add_parser("plan", help="校验 V4.7 规则并生成分波落盘计划")
    _add_common_policy_args(p_plan)
    _add_plan_args(p_plan)
    p_plan.set_defaults(func=cmd_plan)

    p_sync = sub.add_parser("sync-index", help="纯本地零联网：初始化/同步 flow_project_index.json（多 Project 台账与中性角色映射）")
    _add_common_policy_args(p_sync)
    p_sync.add_argument("--project-root", required=True)
    p_sync.add_argument("--episode", required=True)
    p_sync.add_argument("--role-alias", action="append", default=[], help="角色中性代号映射，如 '杨惠敏=RoleScoutA,谢晋元=RoleOfficerA'")
    p_sync.add_argument("--rotate-every-segments", type=int, default=None, help="单 Project 段数轮换阈值（默认 50）")
    p_sync.add_argument("--archive-project", default="", help="将指定 project_id 标记为 archived（保留供 1080p upscale 路由）")
    p_sync.add_argument("--note", default="", help="附加备注")
    p_sync.set_defaults(func=cmd_sync_index)

    p_reg = sub.add_parser("register-project", help="纯本地零联网：登记新 Flow Project 并可选归档老项目")
    _add_common_policy_args(p_reg)
    p_reg.add_argument("--project-root", required=True)
    p_reg.add_argument("--episode", required=True)
    p_reg.add_argument("--project-id", required=True, help="新 Flow Project UUID")
    p_reg.add_argument("--title", default="", help="新项目名称备注")
    p_reg.add_argument("--archive-previous", action="store_true", help="将旧活跃项目标记为 archived")
    p_reg.add_argument("--no-activate", action="store_true", help="仅登记不设为当前 active_project_id")
    p_reg.add_argument("--note", default="", help="项目备注")
    p_reg.set_defaults(func=cmd_register_project)

    p_char = sub.add_parser("setup-characters", help="按当前 Project 建立纯英文中性代号人物卡（0 积分、0 生成类 token、防 r2v 重复传图）")
    _add_common_policy_args(p_char)
    p_char.add_argument("--project-root", required=True)
    p_char.add_argument("--episode", required=True)
    p_char.add_argument("--project-id", default="")
    p_char.add_argument("--project-name", default="")
    p_char.add_argument("--role-alias", action="append", default=[], help="覆盖/补充角色中性代号映射，如 '杨惠敏=RoleScoutA'")
    p_char.add_argument("--portrait-only", action="store_true", help="仅上传头肩肖像图（--image），不额外上传 --body-image")
    p_char.add_argument("--only-used-in-pending", action="store_true", help="仅给未完成 r2v 片段实际引用的角色建卡")
    p_char.add_argument("--roles", default="", help="逗号分隔指定角色键或中性代号")
    p_char.add_argument("--rebind-plan", action="store_true", help="建卡完成后自动原地重绑 flow_run_plan.json 未完成片段")
    p_char.add_argument("--session-mode", choices=("auto", "daemon", "warm", "cold"), default="auto")
    p_char.add_argument("--gflow-python", default="")
    p_char.add_argument("--worker-mock-ipc", action="store_true", help=argparse.SUPPRESS)
    p_char.set_defaults(func=cmd_setup_characters)

    p_rebind = sub.add_parser("rebind-plan", help="纯本地零联网：原地将未完成片段切换至新 Project 并绑定中性人物卡（零破坏定制字段）")
    _add_common_policy_args(p_rebind)
    p_rebind.add_argument("--project-root", required=True)
    p_rebind.add_argument("--episode", required=True)
    p_rebind.add_argument("--project-id", default="", help="目标 Project ID（默认取 flow_project_index.active_project_id）")
    p_rebind.add_argument("--segments", default="", help="逗号分隔仅重绑指定片段（默认全部未完成片段）")
    p_rebind.add_argument("--no-use-characters", action="store_true", help="仅切换 --project，不绑定中性人物卡")
    p_rebind.add_argument("--include-done", action="store_true", help="同时包含已完成片段（默认严禁修改已完成片段）")
    p_rebind.add_argument("--dry-run", action="store_true", help="仅预览变更明细不写盘")
    p_rebind.set_defaults(func=cmd_rebind_plan)

    p_run = sub.add_parser("run", help="按波次分断式执行 Flow 视频生成")
    _add_common_policy_args(p_run)
    _add_plan_args(p_run)
    p_run.add_argument("--wave", type=int, default=0, help="仅执行指定波次编号（从 1 起）")
    p_run.add_argument("--max-waves", type=int, default=1, help="单次命令最多执行波次数（默认 1 波即收口）")
    p_run.add_argument("--segments", default="", help="逗号分隔的指定片段，如 segment_01,segment_03")
    p_run.add_argument("--limit", type=int, default=0, help="本次最多提交片段数（如试跑 --limit 1）")
    p_run.add_argument("--dry-run", action="store_true", help="仅干跑落盘计划与看板，不连网提交")
    p_run.add_argument("--rebuild-plan", action="store_true", help="强制重新生成 flow_run_plan.json")
    p_run.add_argument("--force", action="store_true", help="强制重跑已完成片段")
    p_run.add_argument("--retry-uncertain", action="store_true", help="人工确认 Flow 端未生成后解锁 IN_FLIGHT_UNCERTAIN")
    p_run.add_argument("--skip-credit-probe", action="store_true", help="跳过提交前实时余额探测")
    p_run.add_argument("--skip-heat-rest", action="store_true", help="跳过视频热度感知大休门禁（仅限应急/测试）")
    p_run.add_argument("--allow-over-project-cap", action="store_true", help="显式放行超过单 Project 50 段轮换阈值或已归档项目")
    p_run.add_argument("--rotate-every-segments", type=int, default=None, help="覆写单 Project 段数轮换阈值（默认 50）")
    p_run.add_argument("--cooldown-min", type=float, default=75.0)
    p_run.add_argument("--cooldown-max", type=float, default=105.0)
    p_run.add_argument("--wave-rest-min", type=float, default=720.0)
    p_run.add_argument("--wave-rest-max", type=float, default=900.0)
    p_run.add_argument("--allow-360p", action="store_true", default=False, help="显式放行 360p 草稿测试（默认正片严禁 360p）")
    p_run.add_argument("--page-max-mints", type=int, default=DAEMON_PAGE_MAX_MINTS, help=f"热会话单页面最多连续提交次数后轮换页面（默认 {DAEMON_PAGE_MAX_MINTS}）")
    p_run.add_argument("--page-max-age-sec", type=float, default=DAEMON_PAGE_MAX_AGE, help=f"热会话单页面最长存活秒数后轮换页面（默认 {DAEMON_PAGE_MAX_AGE:g}）")
    p_run.add_argument("--timeout", type=int, default=900)
    p_run.add_argument(
        "--session-mode",
        choices=["auto", "daemon", "warm", "cold"],
        default="auto",
        help="auto 优先复用共享 daemon，否则使用单波 warm。daemon 跨波常驻。cold 仅供本地测试桩。",
    )
    p_run.add_argument("--daemon-idle-timeout", type=float, default=DAEMON_IDLE_TIMEOUT, help="常驻 daemon 空闲自动关闭秒数（默认 1500）")
    p_run.add_argument("--gflow-python", default="", help="显式指定 gflow 所属 uv/venv Python 路径（热会话用）")
    p_run.add_argument("--worker-mock-ipc", action="store_true", help=argparse.SUPPRESS)
    p_run.set_defaults(func=cmd_run)

    p_up = sub.add_parser(
        "upscale",
        help="低频分波独立下载/超分已生成视频（1080p 为 Flow 0 积分原生 1K 替换，推荐在 720p 代理时间线定稿后按 --segments 执行）",
    )
    _add_common_policy_args(p_up)
    p_up.add_argument("--project-root", required=True)
    p_up.add_argument("--episode", required=True)
    p_up.add_argument(
        "--scale",
        default="1080p",
        choices=["1080p", "4k"],
        help="MP4 覆盖倍率：1080p 或 4k",
    )
    p_up.add_argument("--retry-uncertain", action="store_true", help="人工完成对账后允许重试未确认的超分")
    p_up.add_argument("--batch-size", type=int, default=4)
    p_up.add_argument("--segments", default="", help="逗号分隔的目标片段（兼容 1,02,seg_03,segment_04 等格式）")
    p_up.add_argument("--project-id", default="")
    p_up.add_argument("--dry-run", action="store_true")
    p_up.add_argument("--cooldown-min", type=float, default=60.0)
    p_up.add_argument("--cooldown-max", type=float, default=90.0)
    p_up.add_argument("--wave-rest-min", type=float, default=540.0)
    p_up.add_argument("--wave-rest-max", type=float, default=660.0)
    p_up.add_argument("--page-max-mints", type=int, default=DAEMON_PAGE_MAX_MINTS, help=f"热会话单页面最多连续提交次数后轮换页面（默认 {DAEMON_PAGE_MAX_MINTS}）")
    p_up.add_argument("--page-max-age-sec", type=float, default=DAEMON_PAGE_MAX_AGE, help=f"热会话单页面最长存活秒数后轮换页面（默认 {DAEMON_PAGE_MAX_AGE:g}）")
    p_up.add_argument("--timeout", type=int, default=900)
    p_up.add_argument(
        "--session-mode",
        choices=("auto", "warm", "daemon", "cold"),
        default="auto",
        help="auto 优先复用同 profile 的共享 daemon，否则使用单批 warm。cold 仅供本地测试桩。",
    )
    p_up.add_argument("--gflow-python", default="", help="显式指定 gflow 所属 uv/venv Python 路径（热会话用）")
    p_up.add_argument("--worker-mock-ipc", action="store_true", default=False, help=argparse.SUPPRESS)
    p_up.add_argument("--upscale-post-video-cooldown", type=float, default=600.0, help="生视频后隔离冷却秒数，默认 600s（10m），0 关闭")
    p_up.add_argument("--skip-media-probe", action="store_true", default=False, help="跳过 ffprobe 媒体预检与成片硬校验（仅干跑或特殊场景使用）")
    p_up.set_defaults(func=cmd_upscale)

    p_st = sub.add_parser("status", help="零联网查看当前集落盘进度与流量账本")
    _add_common_policy_args(p_st)
    p_st.add_argument("--project-root", required=True)
    p_st.add_argument("--episode", required=True)
    p_st.set_defaults(func=cmd_status)

    p_rb = sub.add_parser("reset-breaker", help="人工完成验证/登录后手动复位熔断器")
    _add_common_policy_args(p_rb)
    p_rb.add_argument("--force", action="store_true", help="人工显式强制复位静默期")
    p_rb.set_defaults(func=cmd_reset_breaker)

    _add_daemon_subcommands(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "browser_engine", "auto") == "playwright":
        os.environ["GFLOW_CLI_BROWSER_ENGINE"] = str(args.browser_engine)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
