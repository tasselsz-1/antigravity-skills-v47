#!/usr/bin/env python3
"""Idempotent launcher/controller for Chief Steward persistent web dashboard (http://127.0.0.1:8765)."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request
import webbrowser
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.chief_steward.paths import StewardPaths, resolve_paths  # noqa: E402
from tools.chief_steward.web_board import DEFAULT_HOST, DEFAULT_PORT  # noqa: E402


def probe_health(port: int = DEFAULT_PORT, timeout: float = 1.5) -> dict[str, Any] | None:
    url = f"http://{DEFAULT_HOST}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok") and data.get("service") == "chief-steward-board":
                    return data
    except Exception:
        return None
    return None


def _pythonw_executable() -> str:
    exe = pathlib.Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    if pyw.exists():
        return str(pyw)
    return str(exe)


def ensure_running(
    paths: StewardPaths,
    *,
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
    wait_sec: float = 8.0,
) -> dict[str, Any]:
    health = probe_health(port)
    url = f"http://{DEFAULT_HOST}:{port}/"
    if health:
        if open_browser:
            webbrowser.open(url)
        return {"started_new": False, "url": url, "health": health}

    server_script = pathlib.Path(__file__).resolve().parent / "web_board.py"
    cmd = [
        _pythonw_executable(),
        "-B",
        str(server_script),
        "--port",
        str(port),
        "--state-dir",
        str(paths.state_dir),
    ]

    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )

    paths.state_dir.mkdir(parents=True, exist_ok=True)
    with paths.web_board_log.open("a", encoding="utf-8") as log_fh:
        subprocess.Popen(
            cmd,
            cwd=str(paths.workspace),
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            creationflags=creationflags,
            close_fds=True,
        )

    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        health = probe_health(port, timeout=1.0)
        if health:
            if open_browser:
                webbrowser.open(url)
            return {"started_new": True, "url": url, "health": health}
        time.sleep(0.25)

    raise RuntimeError(f"Chief Steward Web Board failed to start on {url} within {wait_sec:.0f}s")


def stop_server(paths: StewardPaths, port: int = DEFAULT_PORT) -> dict[str, Any]:
    health = probe_health(port)
    pid = int(health["pid"]) if health and health.get("pid") else 0
    if not pid and paths.web_board_pid_json.exists():
        try:
            pid = int(json.loads(paths.web_board_pid_json.read_text(encoding="utf-8")).get("pid", 0))
        except Exception:
            pid = 0
    if not pid:
        return {"stopped": False, "message": "未检测到运行中的看板进程"}

    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    paths.web_board_pid_json.unlink(missing_ok=True)
    return {"stopped": True, "pid": pid}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch or manage Chief Steward persistent web board")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--open", action="store_true", help="Open browser after ensuring server is up")
    parser.add_argument("--status", action="store_true", help="Check server health only")
    parser.add_argument("--stop", action="store_true", help="Stop background server")
    args = parser.parse_args(argv)

    paths = resolve_paths(state_dir=args.state_dir or None)
    if args.status:
        h = probe_health(args.port)
        print(json.dumps({"running": bool(h), "url": f"http://{DEFAULT_HOST}:{args.port}/", "health": h}, ensure_ascii=False, indent=2))
        return 0 if h else 1
    if args.stop:
        res = stop_server(paths, args.port)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    res = ensure_running(paths, port=args.port, open_browser=args.open)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
