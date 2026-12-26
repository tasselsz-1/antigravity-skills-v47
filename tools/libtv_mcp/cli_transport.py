"""Zero-dependency CLI transport and cross-process single-flight lock for libtv."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Iterator, Mapping, Sequence

from .errors import (
    AuthError,
    CLICallError,
    InsufficientCreditsError,
    LibTVError,
    SingleFlightLockError,
)

_IN_PROCESS_LOCKS_GUARD = threading.Lock()
_IN_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def _get_in_process_lock(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve()).lower()
    with _IN_PROCESS_LOCKS_GUARD:
        lock = _IN_PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _IN_PROCESS_LOCKS[key] = lock
        return lock

if os.name == "nt":
    import msvcrt
else:
    import fcntl


_CLI_CODE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'["\']?code["\']?\s*:\s*(\d+)'),
    re.compile(r"\[(\d{6,})\]"),
)
_CLI_MSG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'["\']?msg["\']?\s*:\s*["\']([^"\']+)["\']'),
    re.compile(r"\[\d{6,}\]\s*:\s*(.+)"),
)
_INSUFFICIENT_CREDIT_KEYWORDS: tuple[str, ...] = (
    "算力不足",
    "积分不足",
    "余额不足",
)
_AUTH_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"未登录"),
    re.compile(r"请先登录"),
    re.compile(r"\bunauthorized\b", re.IGNORECASE),
    re.compile(r'["\']?status["\']?\s*:\s*401\b', re.IGNORECASE),
    re.compile(r"\bHTTP\s*401\b", re.IGNORECASE),
)


@dataclass(frozen=True, slots=True)
class CLIResult:
    """Captured result from a single libtv CLI subprocess invocation."""

    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    elapsed_sec: float


def default_libtv_dir() -> Path:
    """Return the default ~/.libtv directory path."""
    return Path.home() / ".libtv"


def find_libtv_binary(explicit_path: str | Path | None = None) -> str:
    """Locate the native libtv executable without invoking a shell."""
    checked: list[str] = []

    if explicit_path is not None and str(explicit_path).strip():
        candidate = Path(explicit_path).expanduser()
        checked.append(str(candidate))
        if candidate.is_file():
            return str(candidate)

    env_bin = os.environ.get("LIBTV_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        checked.append(str(candidate))
        if candidate.is_file():
            return str(candidate)

    binary_name = "libtv.exe" if os.name == "nt" else "libtv"
    default_bin = default_libtv_dir() / binary_name
    checked.append(str(default_bin))
    if default_bin.is_file():
        return str(default_bin)

    which_hit = shutil.which("libtv")
    checked.append("PATH:libtv")
    if which_hit:
        return which_hit

    raise CLICallError(
        "Unable to locate libtv CLI binary",
        code="BINARY_NOT_FOUND",
        details={"checked": checked},
    )


def parse_json_output(stdout: str, *, argv: Sequence[str] | None = None) -> Any:
    """Parse JSON from CLI stdout, tolerating leading non-JSON log noise."""
    text = (stdout or "").strip()
    argv_list = [str(item) for item in argv] if argv is not None else None

    if not text:
        raise CLICallError(
            "libtv CLI returned empty stdout where JSON was expected",
            code="EMPTY_JSON_OUTPUT",
            stdout=stdout,
            details={"argv": argv_list} if argv_list is not None else {},
        )

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    length = len(text)
    for idx, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            parsed, end_idx = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            continue
        if end_idx == length:
            return parsed

    raise CLICallError(
        "libtv CLI stdout did not contain valid JSON output",
        code="INVALID_JSON_OUTPUT",
        stdout=stdout,
        details={"argv": argv_list} if argv_list is not None else {},
    )


def _extract_cli_code_and_msg(combined: str) -> tuple[int | None, str | None]:
    cli_code: int | None = None
    for pattern in _CLI_CODE_PATTERNS:
        match = pattern.search(combined)
        if match:
            cli_code = int(match.group(1))
            break

    cli_msg: str | None = None
    for pattern in _CLI_MSG_PATTERNS:
        match = pattern.search(combined)
        if match:
            cli_msg = match.group(1).strip()
            break

    return cli_code, cli_msg


def _last_nonempty_line(text: str) -> str | None:
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return None


def detect_cli_error(
    returncode: int,
    stdout: str,
    stderr: str,
    argv: Sequence[str] | None = None,
) -> LibTVError:
    """Classify a failed libtv CLI invocation into a structured LibTVError."""
    combined = f"{stderr or ''}\n{stdout or ''}"
    cli_code, cli_msg = _extract_cli_code_and_msg(combined)
    argv_list = [str(item) for item in argv] if argv is not None else None
    details: dict[str, Any] = {}
    if argv_list is not None:
        details["argv"] = argv_list

    has_credit_code = cli_code == 1200000136 or bool(
        re.search(r"(?:code\s*:\s*1200000136|\[1200000136\])", combined)
    )
    has_credit_keyword = any(kw in combined for kw in _INSUFFICIENT_CREDIT_KEYWORDS)
    if has_credit_code or has_credit_keyword:
        msg = cli_msg or _last_nonempty_line(stderr) or _last_nonempty_line(stdout) or "算力不足"
        return InsufficientCreditsError(
            f"LibTV insufficient credits [1200000136]: {msg}",
            exit_code=returncode,
            cli_code=1200000136,
            retryable=False,
            stderr=stderr,
            stdout=stdout,
            details=details,
        )

    if any(pattern.search(combined) for pattern in _AUTH_ERROR_PATTERNS):
        msg = cli_msg or _last_nonempty_line(stderr) or _last_nonempty_line(stdout) or "LibTV authentication required"
        return AuthError(
            f"LibTV authentication error: {msg}",
            exit_code=returncode,
            cli_code=cli_code,
            stderr=stderr,
            stdout=stdout,
            details=details,
        )

    tail = _last_nonempty_line(stderr) or _last_nonempty_line(stdout) or f"exit code {returncode}"
    if cli_code is not None and cli_msg:
        message = f"libtv CLI failed [{cli_code}]: {cli_msg}"
    elif cli_msg:
        message = f"libtv CLI failed: {cli_msg}"
    else:
        message = f"libtv CLI failed (exit={returncode}): {tail}"

    return CLICallError(
        message,
        exit_code=returncode,
        cli_code=cli_code,
        stderr=stderr,
        stdout=stdout,
        details=details,
    )


class SingleFlightLock:
    """Cross-process non-blocking file lock with sidecar holder metadata."""

    def __init__(self, lock_path: str | Path | None = None) -> None:
        if lock_path is not None:
            resolved = Path(lock_path).expanduser()
        else:
            env_lock = os.environ.get("LIBTV_LOCK_FILE", "").strip()
            resolved = (
                Path(env_lock).expanduser()
                if env_lock
                else default_libtv_dir() / "libtv_mcp_run.lock"
            )
        self.lock_path: Path = resolved
        self.meta_path: Path = Path(f"{self.lock_path}.meta.json")

    def _try_acquire_fd(self) -> int | None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(self.lock_path), flags, 0o666)
        try:
            if os.name == "nt":
                if os.fstat(fd).st_size == 0:
                    try:
                        os.write(fd, b"0")
                    except OSError:
                        pass
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            os.close(fd)
            return None

    def _release_fd(self, fd: int) -> None:
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _write_holder_meta(self, meta: Mapping[str, Any] | None) -> None:
        payload: dict[str, Any] = dict(meta) if meta is not None else {}
        payload["pid"] = os.getpid()
        payload.setdefault(
            "acquired_at",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        payload["lock_path"] = str(self.lock_path)
        raw = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp_path = Path(f"{self.meta_path}.{os.getpid()}.tmp")
        try:
            tmp_path.write_text(raw, encoding="utf-8")
            os.replace(tmp_path, self.meta_path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            self.meta_path.write_text(raw, encoding="utf-8")

    def _read_holder_meta(self) -> dict[str, Any]:
        try:
            if not self.meta_path.is_file():
                return {}
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _cleanup_holder_meta(self) -> None:
        try:
            self.meta_path.unlink(missing_ok=True)
        except OSError:
            pass

    @contextlib.contextmanager
    def acquire(
        self,
        *,
        meta: Mapping[str, Any] | None = None,
        wait_sec: float = 0.0,
        poll_interval_sec: float = 0.1,
    ) -> Iterator[Path]:
        """Acquire the cross-process + in-process lock or fail fast with SingleFlightLockError."""
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        tlock = _get_in_process_lock(self.lock_path)
        t_acquired = False
        fd: int | None = None

        while True:
            if not t_acquired:
                t_acquired = tlock.acquire(blocking=False)
            if t_acquired:
                fd = self._try_acquire_fd()
                if fd is not None:
                    break
                tlock.release()
                t_acquired = False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                holder = self._read_holder_meta()
                holder_pid = holder.get("pid", "unknown")
                raise SingleFlightLockError(
                    f"LibTV single-flight lock is busy (holder pid={holder_pid}): {self.lock_path}",
                    holder=holder,
                    lock_path=str(self.lock_path),
                )
            time.sleep(min(max(0.01, float(poll_interval_sec)), remaining))

        try:
            self._write_holder_meta(meta)
            yield self.lock_path
        finally:
            try:
                try:
                    self._cleanup_holder_meta()
                finally:
                    self._release_fd(fd)
            finally:
                if t_acquired:
                    tlock.release()


class LibTVTransport:
    """Shell-free subprocess transport with zero auto-retry for libtv CLI."""

    def __init__(
        self,
        *,
        libtv_bin: str | Path | None = None,
        default_timeout_sec: float = 120.0,
        run_timeout_sec: float = 900.0,
        lock_path: str | Path | None = None,
    ) -> None:
        self._explicit_bin: str | Path | None = libtv_bin
        self.default_timeout_sec: float = float(default_timeout_sec)
        self.run_timeout_sec: float = float(run_timeout_sec)
        self.lock: SingleFlightLock = SingleFlightLock(lock_path=lock_path)

    @property
    def libtv_bin(self) -> str:
        """Resolved path to the native libtv executable."""
        return find_libtv_binary(self._explicit_bin)

    def build_argv(self, args: Sequence[str]) -> list[str]:
        """Build an exact shell-free argv list for subprocess.run."""
        return [self.libtv_bin, *[str(item) for item in args]]

    def run_raw(
        self,
        args: Sequence[str],
        *,
        timeout_sec: float | None = None,
        check: bool = True,
        env_extra: Mapping[str, str] | None = None,
    ) -> CLIResult:
        """Execute libtv CLI once with shell=False and zero automatic retries."""
        argv = self.build_argv(args)
        is_run_cmd = any(token in ("-r", "--run") for token in argv[1:])
        effective_timeout = float(
            (self.run_timeout_sec if is_run_cmd else self.default_timeout_sec)
            if timeout_sec is None
            else timeout_sec
        )

        env: dict[str, str] | None = None
        if env_extra:
            env = os.environ.copy()
            env.update({str(k): str(v) for k, v in env_extra.items()})

        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = round(time.monotonic() - started, 4)
            out_text = (
                exc.stdout
                if isinstance(exc.stdout, str)
                else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
            )
            err_text = (
                exc.stderr
                if isinstance(exc.stderr, str)
                else (exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "")
            )
            raise CLICallError(
                f"libtv CLI timed out after {effective_timeout}s",
                code="CLI_TIMEOUT",
                retryable=False,
                stderr=err_text,
                stdout=out_text,
                details={
                    "argv": argv,
                    "timeout_sec": effective_timeout,
                    "elapsed_sec": elapsed,
                },
            ) from exc

        elapsed = round(time.monotonic() - started, 4)
        result = CLIResult(
            argv=argv,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            elapsed_sec=elapsed,
        )
        if check and result.returncode != 0:
            raise detect_cli_error(
                result.returncode,
                result.stdout,
                result.stderr,
                argv,
            )
        return result

    def run_json(
        self,
        args: Sequence[str],
        *,
        timeout_sec: float | None = None,
        env_extra: Mapping[str, str] | None = None,
    ) -> tuple[Any, CLIResult]:
        """Run a non-exclusive CLI command once and parse its JSON stdout."""
        result = self.run_raw(
            args,
            timeout_sec=timeout_sec,
            check=True,
            env_extra=env_extra,
        )
        parsed = parse_json_output(result.stdout, argv=result.argv)
        return parsed, result

    def run_exclusive_json(
        self,
        args: Sequence[str],
        *,
        lock_meta: Mapping[str, Any] | None = None,
        timeout_sec: float | None = None,
        lock_wait_sec: float = 0.0,
        env_extra: Mapping[str, str] | None = None,
    ) -> tuple[Any, CLIResult]:
        """Run a credit-consuming --run command under the single-flight lock once."""
        effective_timeout = (
            self.run_timeout_sec if timeout_sec is None else float(timeout_sec)
        )
        with self.lock.acquire(meta=lock_meta, wait_sec=lock_wait_sec):
            result = self.run_raw(
                args,
                timeout_sec=effective_timeout,
                check=True,
                env_extra=env_extra,
            )
            parsed = parse_json_output(result.stdout, argv=result.argv)
            return parsed, result
