from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ext_collab.adapters.base import AdapterErrorCode, AdapterStopError, strict_json
from ext_collab.common import sha256_file, utc_now_iso, write_json_atomic

BROWSER_MUTEX = "ext_collab_phase1_browser"
_SHA256 = re.compile(r"^[0-9A-Fa-f]{64}$")


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def read_optional(path: Path) -> Any:
    if not path.exists():
        return None
    return strict_json(path.read_text(encoding="utf-8-sig"))


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise AdapterStopError(AdapterErrorCode.RESOURCE_BUSY, f"锁已被占用：{path}") from exc
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AdapterStopError(AdapterErrorCode.RESOURCE_BUSY, f"锁已被占用：{path}") from exc
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def machine_lock(name: str) -> Iterator[None]:
    if os.name != "nt":
        from tempfile import gettempdir

        with file_lock(Path(gettempdir()) / f"{name}.lock"):
            yield
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel.CreateMutexW(None, False, f"Global\\{name}")
    if not handle:
        raise ctypes.WinError()
    acquired = False
    try:
        result = kernel.WaitForSingleObject(handle, 0)
        acquired = result in (0, 0x80)  # normal acquisition or abandoned mutex
        if result == 0x102:
            raise AdapterStopError(AdapterErrorCode.RESOURCE_BUSY, f"锁已被占用：{name}")
        if not acquired:
            raise ctypes.WinError()
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def _episode_lock_name(work_dir: Path) -> str:
    key = os.path.normcase(str(work_dir.resolve()))
    token = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"ext_collab_episode_{token}"


def _pid_is_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _windows_mutex_exists(name: str) -> bool:
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32
    kernel.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenMutexW(0x00100000, False, f"Global\\{name}")  # SYNCHRONIZE
    if not handle:
        return False
    kernel.CloseHandle(handle)
    return True


def inspect_episode_lock(work_dir: Path, handoff_dir: Path) -> dict[str, Any]:
    """Non-blocking, contention-free inspection of the episode lock and owner metadata."""
    lock_name = _episode_lock_name(work_dir)
    owner_file = handoff_dir / "autopilot" / "episode.lock.owner.json"
    owner: dict[str, Any] = {}
    try:
        raw = read_optional(owner_file)
        if isinstance(raw, dict):
            owner = raw
    except Exception:
        owner = {}
    pid = owner.get("pid") if isinstance(owner.get("pid"), int) else None
    alive = _pid_is_alive(pid) if pid is not None else False
    mutex_held = _windows_mutex_exists(lock_name) if os.name == "nt" else False
    locked = bool(mutex_held or (alive and pid != os.getpid()))
    return {
        "locked": locked,
        "lock_name": lock_name,
        "owner_pid": pid if (alive or mutex_held) else None,
        "owner_alive": alive,
        "owner_started_at": owner.get("started_at") if (alive or mutex_held) else None,
        "owner_command": owner.get("command") if (alive or mutex_held) else None,
        "is_self": bool(pid == os.getpid() and alive),
    }


@contextmanager
def episode_locks(work_dir: Path, handoff_dir: Path) -> Iterator[None]:
    # The machine lock covers aliases with a different --out-dir.
    lock_name = _episode_lock_name(work_dir)
    owner_file = handoff_dir / "autopilot" / "episode.lock.owner.json"
    try:
        with machine_lock(lock_name):
            with file_lock(handoff_dir / "autopilot" / "episode.lock"):
                try:
                    write_json_atomic(
                        owner_file,
                        {
                            "pid": os.getpid(),
                            "started_at": utc_now_iso(),
                            "command": " ".join(sys.argv[:10])[:300],
                        },
                    )
                except OSError:
                    pass
                try:
                    yield
                finally:
                    try:
                        owner_file.unlink(missing_ok=True)
                    except OSError:
                        pass
    except AdapterStopError as exc:
        if exc.code == AdapterErrorCode.RESOURCE_BUSY:
            info = inspect_episode_lock(work_dir, handoff_dir)
            extra = dict(exc.details) if isinstance(exc.details, dict) else {}
            extra.update(info)
            raise AdapterStopError(exc.code, exc.message, details=extra) from exc
        raise


def file_hashes(paths) -> dict[str, str]:
    return {str(path): sha256_file(Path(path)) for path in paths}


def verify_file_hashes(hashes: dict[str, str]) -> bool:
    return bool(hashes) and all(Path(path).is_file() and sha256_file(Path(path)) == value
                                for path, value in hashes.items())


class Checkpoint:
    def __init__(self, path: Path, project: str):
        self.path = path
        self.project = project
        self._lock = threading.RLock()
        data = read_optional(path)
        if data is None:
            self.data = {"version": 1, "project": project, "steps": {}}
        elif (isinstance(data, dict) and data.get("version") == 1
              and isinstance(data.get("project"), str)
              and Path(data["project"]).resolve() == Path(project).resolve() and isinstance(data.get("steps"), dict)
              and all(isinstance(value, dict) for value in data["steps"].values())):
            self.data = data
        else:
            raise ValueError(f"检查点版本、工作区或步骤无效：{path}")

    def get(self, name: str) -> dict[str, Any]:
        with self._lock:
            return self.data["steps"].get(name, {})

    def update(self, name: str, **changes: Any) -> dict[str, Any]:
        with self._lock:
            entry = self.data["steps"].setdefault(name, {})
            entry.update(changes)
            self.save()
            return entry

    def save(self) -> None:
        with self._lock:
            self.data["updated_at"] = utc_now_iso()
            write_json_atomic(self.path, self.data)
