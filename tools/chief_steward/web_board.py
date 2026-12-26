#!/usr/bin/env python3
"""Lightweight stdlib persistent localhost web dashboard for Chief Steward (127.0.0.1:8765)."""

from __future__ import annotations

import argparse
import datetime as dt
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.chief_steward import portfolio_scanner, qq_mail_watcher  # noqa: E402
from tools.chief_steward.paths import StewardPaths, resolve_paths  # noqa: E402

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
BOARD_VERSION = "1.0.0"
UI_HTML_PATH = pathlib.Path(__file__).resolve().parent / "web_board_ui.html"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def _open_in_explorer(target: pathlib.Path) -> None:
    if sys.platform != "win32":
        return
    if target.is_file():
        subprocess.Popen(["explorer.exe", f"/select,{target}"], shell=False)
    else:
        subprocess.Popen(["explorer.exe", str(target)], shell=False)


class StewardBoardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        paths: StewardPaths,
        *,
        live_disk: bool = True,
        allowed_open_roots: tuple[pathlib.Path, ...] = portfolio_scanner.ALLOWED_OPEN_ROOTS,
        open_handler: Callable[[pathlib.Path], None] | None = None,
        mail_checker: Callable[[StewardPaths], dict[str, Any]] | None = None,
    ) -> None:
        self.paths = paths
        self.live_disk = live_disk
        self.allowed_open_roots = allowed_open_roots
        self.open_handler = open_handler or _open_in_explorer
        self.mail_checker = mail_checker or qq_mail_watcher.check_qq_mail
        self.started_at = _now_iso()
        self.started_mono = time.monotonic()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._poller_thread: threading.Thread | None = None
        super().__init__(server_address, StewardBoardHandler)

    def start_mail_poller(self) -> None:
        if self._poller_thread and self._poller_thread.is_alive():
            return

        def _loop() -> None:
            # Short initial delay so server comes up instantaneously
            if self._stop_event.wait(5.0):
                return
            while not self._stop_event.is_set():
                cfg = qq_mail_watcher.ensure_config(self.paths)
                interval_min = max(5, min(int(cfg.get("poll_interval_minutes", 15)), 120))
                user, auth = qq_mail_watcher.get_credentials(cfg)
                if user and auth:
                    try:
                        with self._lock:
                            self.mail_checker(self.paths)
                    except Exception:
                        pass
                if self._stop_event.wait(interval_min * 60.0):
                    break

        self._poller_thread = threading.Thread(target=_loop, name="qq-mail-readonly-poller", daemon=True)
        self._poller_thread.start()

    def stop_mail_poller(self) -> None:
        self._stop_event.set()


class StewardBoardHandler(BaseHTTPRequestHandler):
    server: StewardBoardServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Quiet stdout/stderr for background pythonw daemon; log only if explicitly desired
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html_bytes: bytes) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)

    def _check_local_origin(self) -> tuple[bool, str]:
        port = self.server.server_port
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in allowed_hosts:
            return False, f"Invalid Host header: {host}"
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
            if origin not in allowed_origins:
                return False, f"Cross-origin POST rejected: {origin}"
        return True, ""

    def _read_json_body(self) -> dict[str, Any]:
        length_str = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_str)
        except ValueError:
            raise ValueError("Invalid Content-Length")
        if length <= 0:
            return {}
        if length > 256 * 1024:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            if not UI_HTML_PATH.exists():
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "UI template missing"})
                return
            self._send_html(UI_HTML_PATH.read_bytes())
            return

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "chief-steward-board",
                    "version": BOARD_VERSION,
                    "pid": os.getpid(),
                    "port": self.server.server_port,
                    "started_at": self.server.started_at,
                    "uptime_sec": round(time.monotonic() - self.server.started_mono, 1),
                },
            )
            return

        if path == "/api/snapshot":
            snap = portfolio_scanner.scan_portfolio(self.server.paths, live_disk=self.server.live_disk)
            self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
            return

        if path == "/api/export-markdown":
            snap = portfolio_scanner.scan_portfolio(self.server.paths, live_disk=self.server.live_disk)
            md = portfolio_scanner.render_decisions_markdown(snap)
            self._send_json(HTTPStatus.OK, {"ok": True, "markdown": md, "generated_at": snap["generated_at"]})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        ok_origin, err_origin = self._check_local_origin()
        if not ok_origin:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": err_origin})
            return

        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/api/refresh":
            if body.get("include_mail"):
                cfg = qq_mail_watcher.ensure_config(self.server.paths)
                user, auth = qq_mail_watcher.get_credentials(cfg)
                if user and auth:
                    with self.server._lock:
                        self.server.mail_checker(self.server.paths)
            snap = portfolio_scanner.scan_portfolio(self.server.paths, live_disk=self.server.live_disk)
            self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
            return

        if path == "/api/decisions":
            try:
                with self.server._lock:
                    decisions = portfolio_scanner.save_decisions(self.server.paths, body)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "decisions": decisions})
            return

        if path == "/api/mail/check":
            with self.server._lock:
                mail_state = self.server.mail_checker(self.server.paths)
            self._send_json(HTTPStatus.OK, {"ok": True, "mail": mail_state})
            return

        if path == "/api/mail/ack":
            with self.server._lock:
                mail_state = qq_mail_watcher.acknowledge_mail_alerts(self.server.paths)
            self._send_json(HTTPStatus.OK, {"ok": True, "mail": mail_state})
            return

        if path == "/api/open-path":
            target = str(body.get("path") or "").strip()
            allowed, resolved, reason = portfolio_scanner.is_allowed_open_path(
                target, allowed_roots=self.server.allowed_open_roots
            )
            if not allowed or resolved is None:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": reason})
                return
            try:
                self.server.open_handler(resolved)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "opened": str(resolved)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})


def create_server(
    paths: StewardPaths,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    live_disk: bool = True,
    allowed_open_roots: tuple[pathlib.Path, ...] = portfolio_scanner.ALLOWED_OPEN_ROOTS,
    open_handler: Callable[[pathlib.Path], None] | None = None,
    mail_checker: Callable[[StewardPaths], dict[str, Any]] | None = None,
) -> StewardBoardServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Chief Steward Web Board must bind strictly to localhost/127.0.0.1")
    return StewardBoardServer(
        (host, port),
        paths,
        live_disk=live_disk,
        allowed_open_roots=allowed_open_roots,
        open_handler=open_handler,
        mail_checker=mail_checker,
    )


def _write_pid_file(paths: StewardPaths, port: int) -> None:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "host": DEFAULT_HOST,
        "port": port,
        "url": f"http://{DEFAULT_HOST}:{port}/",
        "started_at": _now_iso(),
    }
    tmp = paths.web_board_pid_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(paths.web_board_pid_json)


def _remove_pid_file(paths: StewardPaths) -> None:
    try:
        if paths.web_board_pid_json.exists():
            data = json.loads(paths.web_board_pid_json.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid():
                paths.web_board_pid_json.unlink(missing_ok=True)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chief Steward persistent localhost web dashboard")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--no-mail-poll", action="store_true")
    args = parser.parse_args(argv)

    paths = resolve_paths(state_dir=args.state_dir or None)
    server = create_server(paths, host=DEFAULT_HOST, port=args.port)
    _write_pid_file(paths, server.server_port)
    if not args.no_mail_poll:
        server.start_mail_poller()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_mail_poller()
        server.server_close()
        _remove_pid_file(paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
