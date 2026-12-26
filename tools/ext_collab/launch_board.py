#!/usr/bin/env python3
"""Reliable launcher for the local AGY multi-worker board (127.0.0.1:18765-18795)."""
from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlencode

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from ext_collab.common import resolve_episode_paths  # noqa: E402
from ext_collab.ext_desk import (  # noqa: E402
    DEFAULT_PORT,
    _desk_state_dir,
    can_open_interactive_browser,
    open_browser_url,
)

PORT_SCAN_RANGE = tuple(range(DEFAULT_PORT, DEFAULT_PORT + 31))
_BOARD_URL_RE = re.compile(
    r"https?://(?:127\.0\.0\.1|localhost):187(?:6[5-9]|[78]\d|9[0-5])(?:/(?:board|p2)?(?:\?|\s|$)|\?)",
    re.IGNORECASE,
)


def read_desk_token(state_dir: Path | None = None) -> str:
    """Read the persisted local Desk token if present."""
    if state_dir is None:
        override = os.environ.get("EXT_COLLAB_DESK_TOKEN_FILE")
        target = Path(override).absolute() if override else (_desk_state_dir() / "desk_token.txt")
    else:
        target = Path(state_dir) / "desk_token.txt"
    try:
        if target.is_file():
            return target.read_text(encoding="utf-8-sig").strip()
    except OSError:
        pass
    return ""


def read_last_episode_dir(state_dir: Path | None = None) -> Path | None:
    """Read and validate the last episode directory without cmd.exe special-char truncation."""
    target = (Path(state_dir) if state_dir is not None else _desk_state_dir()) / "last_episode_dir.txt"
    try:
        if not target.is_file():
            return None
        for raw_line in target.read_text(encoding="utf-8-sig").splitlines():
            cleaned = raw_line.strip().strip('"').strip()
            if not cleaned:
                continue
            candidate = Path(cleaned)
            if candidate.is_dir():
                return candidate
            return None
    except OSError:
        return None
    return None


def _is_tcp_port_open(port: int, timeout: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        sock.close()


def _probe_session(port: int, token: str, timeout: float = 3.5) -> dict[str, Any] | None:
    if not token:
        return None
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/api/session", headers={"X-Desk-Token": token})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if isinstance(payload, dict) and payload.get("app") == "ext_collab_desk":
            return payload
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return None


def find_running_board(
    token: str,
    ports: Sequence[int] = PORT_SCAN_RANGE,
    tcp_timeout: float = 0.25,
    http_timeout: float = 3.5,
) -> tuple[int, dict[str, Any]] | None:
    """Find a live ext_collab_desk server across the loopback port range."""
    if not token or not ports:
        return None
    first = int(ports[0])
    if _is_tcp_port_open(first, timeout=tcp_timeout):
        session = _probe_session(first, token, timeout=http_timeout)
        if session is not None:
            return first, session
    remaining = [int(p) for p in ports[1:]]
    if not remaining:
        return None
    open_ports: list[int] = []
    with ThreadPoolExecutor(max_workers=min(16, len(remaining))) as pool:
        results = list(pool.map(lambda p: (p, _is_tcp_port_open(p, timeout=tcp_timeout)), remaining))
    for port, is_open in results:
        if is_open:
            open_ports.append(port)
    for port in sorted(open_ports):
        session = _probe_session(port, token, timeout=http_timeout)
        if session is not None:
            return port, session
    return None


def _norm_path(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    return os.path.normcase(str(resolved))


def match_episode_in_session(ep_dir: Path, session_data: dict[str, Any]) -> str | None:
    """Return the episode name if ep_dir belongs to the running server's project."""
    candidates = {_norm_path(ep_dir)}
    try:
        paths = resolve_episode_paths(episode_dir=str(ep_dir))
        candidates.add(_norm_path(paths.work_dir))
    except Exception:
        pass
    for item in session_data.get("episodes") or ():
        if not isinstance(item, dict):
            continue
        work_dir = item.get("work_dir")
        name = item.get("name")
        if isinstance(work_dir, str) and work_dir.strip() and isinstance(name, str) and name.strip():
            if _norm_path(Path(work_dir)) in candidates:
                return name.strip()
    return None


def select_episode(port: int, token: str, episode_name: str, timeout: float = 3.5) -> bool:
    """Switch the active episode on an already-running Desk server."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        body = json.dumps({"episode": episode_name}, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST",
            "/api/episodes/select",
            body=body,
            headers={
                "X-Desk-Token": token,
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _visible_chrome_window_pids() -> set[int] | None:
    """Return PIDs of chrome.exe processes owning a visible or minimized top-level window on the current desktop.

    Returns None on unexpected Win32 error so callers fail safe and never terminate user windows.
    """
    if os.name != "nt":
        return set()
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited = 0x1000

        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        pid_cache: dict[int, bool] = {}
        visible_pids: set[int] = set()

        def _is_chrome_pid(pid: int) -> bool:
            cached = pid_cache.get(pid)
            if cached is not None:
                return cached
            is_chrome = False
            handle = kernel32.OpenProcess(process_query_limited, False, pid)
            if handle:
                try:
                    size = wintypes.DWORD(1024)
                    buf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        is_chrome = Path(buf.value).name.lower() == "chrome.exe"
                finally:
                    kernel32.CloseHandle(handle)
            pid_cache[pid] = is_chrome
            return is_chrome

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not (user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            cls_buf = ctypes.create_unicode_buffer(128)
            if not user32.GetClassNameW(hwnd, cls_buf, 128):
                return True
            if not cls_buf.value.startswith("Chrome_WidgetWin_"):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and _is_chrome_pid(pid.value):
                visible_pids.add(int(pid.value))
            return True

        user32.EnumWindows(enum_proc_type(_cb), 0)
        return visible_pids
    except Exception:
        return None


def _has_visible_chrome_window(custom_profile_pids: set[int] | None = None) -> bool:
    """Check whether any default-profile chrome.exe owns a visible or minimized top-level window."""
    visible_pids = _visible_chrome_window_pids()
    if visible_pids is None:
        # Fail safe: assume visible Chrome may exist so we never terminate user windows.
        return True
    if custom_profile_pids:
        visible_pids = visible_pids - custom_profile_pids
    return bool(visible_pids)


def _custom_profile_chrome_pids(processes: Sequence[dict[str, Any]]) -> set[int]:
    """Return main chrome.exe PIDs launched with an explicit custom --user-data-dir profile."""
    custom: set[int] = set()
    for proc in processes:
        name = str(proc.get("name") or "").lower()
        if name != "chrome.exe":
            continue
        low_cmd = str(proc.get("cmdline") or "").lower()
        if "--type=" in low_cmd:
            continue
        if "--user-data-dir=" not in low_cmd and "--user-data-dir " not in low_cmd:
            continue
        try:
            pid = int(proc["pid"])
        except (KeyError, TypeError, ValueError):
            continue
        if pid > 0:
            custom.add(pid)
    return custom


def _find_trapped_board_chrome_pids(processes: Sequence[dict[str, Any]]) -> list[int]:
    """Identify only main chrome.exe processes launched for the local board URL on the default profile."""
    trapped: list[int] = []
    for proc in processes:
        name = str(proc.get("name") or "").lower()
        if name != "chrome.exe":
            continue
        cmdline = str(proc.get("cmdline") or "")
        low_cmd = cmdline.lower()
        if "--type=" in low_cmd or "--user-data-dir=" in low_cmd or "--user-data-dir " in low_cmd:
            continue
        if not _BOARD_URL_RE.search(cmdline):
            continue
        parent_name = str(proc.get("parent_name") or "").lower()
        if parent_name not in ("python.exe", "pythonw.exe", ""):
            continue
        try:
            pid = int(proc["pid"])
        except (KeyError, TypeError, ValueError):
            continue
        if pid > 0:
            trapped.append(pid)
    return sorted(set(trapped))


def _query_windows_chrome_main_processes() -> list[dict[str, Any]]:
    ps = (
        "$procs = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
        "| Where-Object { $_.CommandLine -and ($_.CommandLine -notmatch '--type=') }; "
        "$out = @(); "
        "foreach ($p in $procs) { "
        "  $parent = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $p.ParentProcessId) -ErrorAction SilentlyContinue; "
        "  $out += [pscustomobject]@{ "
        "    pid = [int]$p.ProcessId; "
        "    ppid = [int]$p.ParentProcessId; "
        "    name = [string]$p.Name; "
        "    parent_name = if ($parent) { [string]$parent.Name } else { '' }; "
        "    cmdline = [string]$p.CommandLine "
        "  } "
        "}; "
        "if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $out -Compress }"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        parsed = json.loads(res.stdout.strip())
        if isinstance(parsed, dict):
            return [parsed]
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def cleanup_trapped_board_chrome(
    *,
    desktop_checker: Callable[[], tuple[bool, str]] = can_open_interactive_browser,
    visible_window_checker: Callable[[], bool] | None = None,
    visible_pids_getter: Callable[[], set[int] | None] = _visible_chrome_window_pids,
    process_lister: Callable[[], list[dict[str, Any]]] = _query_windows_chrome_main_processes,
    killer: Callable[[int], bool] | None = None,
) -> list[int]:
    """Release Chrome's default-profile singleton lock only if a board-launched Chrome is trapped off-desktop."""
    if os.name != "nt":
        return []
    ok, _ = desktop_checker()
    if not ok:
        return []
    processes = process_lister()
    trapped = _find_trapped_board_chrome_pids(processes)
    if not trapped:
        return []
    if visible_window_checker is not None:
        if visible_window_checker():
            return []
    else:
        visible_pids = visible_pids_getter()
        if visible_pids is None:
            return []
        custom_pids = _custom_profile_chrome_pids(processes)
        if visible_pids - custom_pids:
            return []

    def _default_kill(pid: int) -> bool:
        r = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return r.returncode == 0

    kill_fn = killer or _default_kill
    cleaned: list[int] = []
    for pid in trapped:
        if kill_fn(pid):
            cleaned.append(pid)
    if cleaned:
        time.sleep(0.5)
        pids_str = ", ".join(str(p) for p in cleaned)
        print(
            f"[自动修复] 检测到后台隐藏桌面残留的看板 Chrome 进程（PID={pids_str}），"
            "已释放单实例锁并在前台重新打开看板。",
            flush=True,
        )
    return cleaned


def _resolve_target_episode(raw_ep_dir: str | None, state_dir: Path | None = None) -> Path | None:
    if raw_ep_dir:
        cleaned = raw_ep_dir.strip().strip('"').strip()
        if cleaned:
            return Path(cleaned)
    last_dir = read_last_episode_dir(state_dir)
    if last_dir is not None:
        return last_dir
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            entered = input("请拖入或输入单集目录（如 ...\\中间文件\\在制工作区\\第02集），按回车: ")
        except EOFError:
            return None
        cleaned = entered.strip().strip('"').strip()
        return Path(cleaned) if cleaned else None
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="唤起或启动本地多工兵指挥看板")
    parser.add_argument("episode_dir_pos", nargs="?", help="可选：拖入或传入的单集目录")
    parser.add_argument("--episode-dir", dest="episode_dir_opt", help="可选：单集目录")
    parser.add_argument("--route", choices=("/board", "/", "/p2"), default="/board", help="打开路由，默认 /board")
    parser.add_argument("--account", choices=("main", "alt"), default="main", help="启动新服务时的默认账号槽")
    parser.add_argument("--no-open", action="store_true", help="仅探测或启动，不打开浏览器")
    args = parser.parse_args(list(argv) if argv is not None else None)

    raw_ep_dir = args.episode_dir_opt or args.episode_dir_pos
    explicit_ep = Path(raw_ep_dir.strip().strip('"').strip()) if raw_ep_dir and raw_ep_dir.strip() else None

    token = read_desk_token()
    running = find_running_board(token) if token else None

    if running is not None:
        port, session = running
        should_reuse = True
        active_ep = str(session.get("active_episode") or session.get("episode") or "")
        if explicit_ep is not None:
            matched_name = match_episode_in_session(explicit_ep, session)
            if matched_name:
                if select_episode(port, token, matched_name):
                    active_ep = matched_name
            else:
                should_reuse = False

        if should_reuse:
            public_url = f"http://127.0.0.1:{port}{args.route}"
            auth_url = f"{public_url}?" + urlencode({"token": token})
            if not args.no_open:
                ok, desktop_desc = can_open_interactive_browser()
                if not ok:
                    print(
                        f"[提示] 当前处于非交互桌面（{desktop_desc}），无法直接弹出可见浏览器窗口。"
                        f"请在 Windows 桌面双击「启动本地看板.bat」或手动访问：{public_url}",
                        flush=True,
                    )
                    return 2
                cleanup_trapped_board_chrome()
                if not open_browser_url(auth_url):
                    print(f"[错误] 浏览器唤起失败，请手动访问：{public_url}", file=sys.stderr, flush=True)
                    return 1
            label = f"（{active_ep}）" if active_ep else ""
            print(f"[看板] 已唤起本地看板{label}：{public_url}", flush=True)
            return 0

    ep_dir = _resolve_target_episode(raw_ep_dir)
    if ep_dir is None or not ep_dir.is_dir():
        print("未找到有效的单集目录，请拖入具体单集目录（如 ...\\中间文件\\在制工作区\\第02集）。", file=sys.stderr, flush=True)
        return 1

    if not args.no_open:
        cleanup_trapped_board_chrome()

    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(_THIS_DIR / "ext_bridge.py"),
        "desk",
        "--episode-dir",
        str(ep_dir),
        "--account",
        args.account,
        "--no-auto-advance",
    ]
    if args.route == "/board":
        cmd.append("--board")
    elif args.route == "/p2":
        cmd.append("--p2")
    if args.no_open:
        cmd.append("--no-open")

    try:
        return int(subprocess.run(cmd, check=False).returncode)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
