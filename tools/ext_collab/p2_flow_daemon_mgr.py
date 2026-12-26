"""Read local Flow account state and retire a session after a confirmed restriction."""

from __future__ import annotations

import atexit
import copy
import json
import math
import re
import queue
from pathlib import Path
import subprocess
import sys
import threading
import time

SCRIPTS = Path(__file__).resolve().parents[2] / ".agents/skills/video-recreation/scripts"
_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
WAIT_FIELDS = (
    "next_chrome_launch_wait_sec",
    "next_waf_slot_wait_sec",
    "next_hour_slot_wait_sec",
    "cross_modal_cooldown_remaining_sec",
    "min_gap_wait_sec",
    "s2s_wait_sec",
)


def _seconds(value):
    result = float(value or 0)
    if not math.isfinite(result) or result < 0:
        raise ValueError("无效的账本等待时间")
    return result


def normalize_state(profile, summary, *, enabled=True):
    """Expose only operational counters. Registry secrets and raw exceptions stay private."""
    waits = {key: _seconds(summary.get(key)) for key in WAIT_FIELDS}
    wait = max(waits.values())
    manual = bool(summary.get("breaker_requires_manual_reset"))
    blocked = any(summary.get(k) for k in ("breaker_open", "upload_breaker_open", "auth_challenge"))
    blocked = blocked or manual or str(summary.get("http_status")) in {"403", "429"}
    pools = summary.get("pools") or {}
    pool = pools.get("nano3_1k") or pools.get("nano2_shared")
    remaining = None
    if pool:
        remaining = max(0, int(pool["cap"]) - int(pool["used"]))
    elif summary.get("effective_max_per_day", 0) > 0:
        remaining = max(0, int(summary["effective_max_per_day"]) - int(summary["day_count"]))
    if blocked:
        status = "breaker_open"
    elif not enabled:
        status = "disabled"
    elif wait or remaining == 0 or summary.get("heat_rest_due"):
        status = "cooldown"
    else:
        status = "healthy"
    return {
        "profile": profile,
        "status": status,
        "next_ready_sec": wait,
        "daily_remaining": remaining,
        "breaker_open": bool(blocked),
        "breaker_requires_manual_reset": manual,
        **waits,
    }


def _snapshot(config_path, modality):
    """Run only in the -B child, where dependencies can't write repository bytecode."""
    sys.path.insert(0, str(SCRIPTS))
    from flow_account_isolation import load_accounts_registry, resolve_profile_ledger_path
    from flow_traffic_guard import TrafficGovernor, TrafficPolicy

    registry, resolved = load_accounts_registry(config_path)
    if not registry:
        return {}
    result = {}
    for profile, cfg in registry["accounts"].items():
        try:
            ledger = resolve_profile_ledger_path(profile, config_path=resolved)
            # TrafficGovernor treats unreadable or malformed files as an empty ledger.
            # Verify the source before interpreting the operational summary.
            if not isinstance(json.loads(ledger.read_text(encoding="utf-8-sig")), dict):
                raise ValueError("无效的账本")
            gov = TrafficGovernor(ledger)
            summarize = gov.summarize_image if modality == "image" else gov.summarize
            result[profile] = normalize_state(
                profile, summarize(TrafficPolicy()), enabled=cfg.get("enabled", True)
            )
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
            result[profile] = normalize_state(profile, {}, enabled=False)
            result[profile]["reason"] = "本地账本不可用"
    return result


def _read_snapshot(config_path, modality):
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), modality]
    if config_path is not None:
        cmd.append(str(config_path))
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=10, check=True)
        return json.loads(proc.stdout.decode("utf-8"))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法读取本地 Flow 账号账本") from exc


_SNAPSHOT_TTL_SEC = 10
_snapshot_lock = threading.Lock()
_snapshots = {}


def read_account_states(*, config_path=None, modality="image", refresh=False):
    """Coalesce dashboard polls. Preflight callers can request a fresh ledger read."""
    if modality not in {"image", "video"}:
        raise ValueError("仅支持 image、video")
    key = (modality, str(Path(config_path).resolve()) if config_path is not None else None)
    with _snapshot_lock:
        now = time.monotonic()
        for old_key, (stamp, _) in list(_snapshots.items()):
            if now - stamp >= _SNAPSHOT_TTL_SEC:
                del _snapshots[old_key]
        cached = _snapshots.get(key)
        if cached and not refresh:
            if cached[1] is None:
                raise RuntimeError("无法读取本地 Flow 账号账本")
            return copy.deepcopy(cached[1])
        try:
            states = _read_snapshot(config_path, modality)
        except RuntimeError:
            _snapshots[key] = (time.monotonic(), None)
            raise
        _snapshots[key] = (time.monotonic(), states)
        return copy.deepcopy(states)


def restricted(state):
    return bool(
        state.get("breaker_open") or state.get("breaker_requires_manual_reset")
        or state.get("auth_challenge") or state.get("upload_breaker_open")
        or state.get("status") == "breaker_open" or str(state.get("http_status")) in {"403", "429"}
    )


class FlowDaemonManager:
    """Inspect local Flow account state, host per-profile daemon serve, and shut down restricted sessions."""

    def __init__(self, *, state_reader=None, stop_runner=None, popen_factory=None, status_runner=None):
        self.state_reader = state_reader
        self.stop_runner = stop_runner or subprocess.run
        self.popen_factory = popen_factory or subprocess.Popen
        self.status_runner = status_runner or subprocess.run
        self._lock = threading.RLock()
        self._managed = {}
        self._cleanup_registered = False

    @staticmethod
    def _validate_profile(profile):
        if not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile):
            raise ValueError("无效 Flow 账号名")

    def _read_profile_state(self, profile, *, modality="image", refresh=True):
        if self.state_reader is None:
            states = read_account_states(modality=modality, refresh=refresh)
        else:
            states = self.state_reader(modality=modality)
        return dict(states.get(profile, {"profile": profile, "status": "disabled"}))

    @staticmethod
    def _failure(profile, code, reason):
        status = ("COOLDOWN" if code in (42, 46) else "BLOCKED" if code in
                  (43, 44, 45, 47, 48, 403, 429) else "START_FAILED")
        return {"ok": False, "status": status, "profile": profile, "exit_code": code, "reason": reason}

    def _probe(self, profile):
        command = [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "flow_image_runner.py"),
                   "daemon", "status", "--profile", profile]
        completed = self.status_runner(command, capture_output=True, timeout=15, check=False)
        if completed.returncode:
            return self._failure(profile, completed.returncode, "daemon 状态检查未通过")
        doc = json.loads(completed.stdout)
        if (not isinstance(doc, dict) or doc.get("ok") is not True or doc.get("profile") != profile
                or type(doc.get("alive")) is not bool or doc.get("healthy") is not doc["alive"]):
            raise ValueError("daemon 状态回执无效")
        return doc

    def preflight(self, profile, *, modality="video", refresh=True):
        if self.state_reader is None:
            states = read_account_states(modality=modality, refresh=refresh)
        else:
            states = self.state_reader(modality=modality)
        state = dict(states.get(profile, {"profile": profile, "status": "disabled"}))
        paused = any(restricted(entry) for entry in states.values())
        wait = max(_seconds(state.get("next_ready_sec")), _seconds(state.get("cross_modal_cooldown_remaining_sec")))
        return {
            **state, "modality": modality, "next_ready_sec": wait, "submission_paused": paused,
            "ready": not paused and state["status"] == "healthy" and wait == 0,
        }

    def ensure_daemon(self, profile, *, browser_engine="playwright", idle_timeout_sec=1500,
                      ready_timeout_sec=30.0, poll_interval_sec=0.5):
        """Reuse an existing healthy daemon or start a managed foreground daemon serve for this profile."""
        self._validate_profile(profile)
        if browser_engine not in {"playwright"}:
            raise ValueError("仅支持 playwright 浏览器引擎")
        timeout_sec = int(idle_timeout_sec)
        if timeout_sec < 60:
            raise ValueError("idle_timeout_sec 须不小于 60 秒")
        with self._lock:
            try:
                state = self._read_profile_state(profile, modality="image", refresh=True)
            except (OSError, RuntimeError, ValueError) as exc:
                return self._failure(profile, None, str(exc))
            if restricted(state):
                return {"ok": False, "status": "BLOCKED", "profile": profile, "reason": "账本已有熔断"}
            if state.get("status") not in {"healthy", "cooldown"}:
                return self._failure(profile, None, "账号未启用或账本不可读")
            wait = max(
                _seconds(state.get("next_ready_sec")),
                _seconds(state.get("next_chrome_launch_wait_sec")),
                _seconds(state.get("cross_modal_cooldown_remaining_sec")),
            )
            if wait > 0 or state.get("status") == "cooldown":
                return {"ok": False, "status": "COOLDOWN", "profile": profile,
                        "wait_sec": wait, "reason": "本地冷却或日启配额未满"}
            try:
                probe = self._probe(profile)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                return self._failure(profile, None, "无法确认 daemon 状态")
            if not probe.get("ok"):
                return probe
            existing = self._managed.get(profile)
            if existing and existing[0].poll() is not None:
                self._managed.pop(profile)
                existing = None
            if existing and (not probe["alive"] or probe.get("pid") != existing[1].get("pid")
                             or probe.get("chrome_launch_id") != existing[1].get("chrome_launch_id")):
                return self._failure(profile, None, "托管会话身份变更，须人工核查")
            if probe["alive"]:
                return {"ok": True, "profile": profile,
                        "status": "REUSED_MANAGED" if existing else "REUSED_EXTERNAL"}
            command = [
                sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "flow_image_runner.py"),
                "daemon", "serve", "--profile", profile,
                "--browser-engine", browser_engine,
                "--idle-timeout-sec", str(timeout_sec), "--startup-timeout", str(ready_timeout_sec),
            ]
            try:
                proc = self.popen_factory(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                return {"ok": False, "status": "START_FAILED", "profile": profile, "reason": str(exc)}
            if not self._cleanup_registered:
                atexit.register(self.stop_all)
                self._cleanup_registered = True
            # serve prints its own worker identity once. A status probe alone could
            # acknowledge a competing launcher. Read only the bounded startup receipt.
            receipt_queue = queue.Queue(maxsize=1)
            def read_startup():
                try:
                    with proc.stdout as stream:
                        receipt_queue.put(json.loads(stream.readline(65537)))
                except (OSError, TypeError, ValueError):
                    receipt_queue.put({})
            threading.Thread(target=read_startup, daemon=True).start()
            try:
                receipt = receipt_queue.get(timeout=max(1, ready_timeout_sec) + 15)
            except queue.Empty:
                # Retain the launcher so close can collect a late ownership receipt.
                self._managed[profile] = (proc, {}, receipt_queue)
                return self._failure(profile, None, "热会话启动未确认，请核对托管进程")
            if not isinstance(receipt, dict) or receipt.get("ok") is not True:
                try:
                    rc = proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    rc = None
                    self._managed[profile] = (proc, {}, None)
                return self._failure(profile, rc, "热会话启动失败")
            if receipt.get("profile") != profile or not receipt.get("healthy"):
                self._managed[profile] = (proc, {}, None)
                return self._failure(profile, None, "热会话身份或健康回执无效")
            if receipt.get("already_running") and receipt.get("foreground") is False:
                proc.wait(timeout=5)
                return {"ok": True, "status": "REUSED_EXTERNAL", "profile": profile}
            if (receipt.get("foreground") is not True or not receipt.get("state_file")
                    or type(receipt.get("pid")) is not int or receipt["pid"] <= 0
                    or not receipt.get("chrome_launch_id")):
                self._managed[profile] = (proc, {}, None)
                return self._failure(profile, None, "缺少托管实例身份")
            self._managed[profile] = (proc, receipt, None)
            return {"ok": True, "status": "STARTED", "profile": profile, "pid": receipt["pid"]}

    def stop_daemon(self, profile, force=False):
        """Stop a managed daemon cleanly, or an externally owned daemon only on a confirmed restriction."""
        result = {"profile": profile, "status": "UNCONFIRMED", "stopped": False}
        self._validate_profile(profile)
        with self._lock:
            managed = self._managed.get(profile)
            if managed:
                proc, identity, pending = managed
                if not identity and pending:
                    try:
                        identity = pending.get(timeout=5)
                    except queue.Empty:
                        return {**result, "status": "STOP_FAILED", "reason": "启动回执仍未确认"}
                    self._managed[profile] = (proc, identity, None)
                if proc.poll() is not None and not identity:
                    self._managed.pop(profile)
                    return result
                if (not isinstance(identity, dict) or identity.get("foreground") is not True
                        or identity.get("profile") != profile or not identity.get("chrome_launch_id")
                        or not identity.get("state_file") or not identity.get("pid")):
                    return {**result, "status": "STOP_FAILED", "reason": "缺少托管实例身份"}
                command = [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                           "stop-owned", identity["state_file"], str(identity["pid"]), identity["chrome_launch_id"]]
                try:
                    completed = self.stop_runner(command, capture_output=True, timeout=45, check=False)
                    if completed.returncode or json.loads(completed.stdout).get("stopped") is not True:
                        return {**result, "status": "STOP_FAILED", "reason": "托管会话关停未确认"}
                    proc.wait(timeout=8)
                except (OSError, ValueError, subprocess.SubprocessError):
                    return {**result, "status": "STOP_FAILED", "reason": "托管进程未确认退出"}
                self._managed.pop(profile)
                return {"profile": profile, "status": "STOPPED", "stopped": True}
        if not force:
            return result
        try:
            state = self.preflight(profile, modality="image", refresh=True)
            if not restricted(state):
                return result
            command = [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "flow_image_runner.py"),
                       "daemon", "stop", "--profile", profile]
            completed = self.stop_runner(command, capture_output=True, timeout=45, check=False)
            if completed.returncode:
                return {**result, "status": "STOP_FAILED", "exit_code": completed.returncode}
            receipt = json.loads(completed.stdout)
            if isinstance(receipt, dict) and receipt.get("stopped") is True:
                return {**result, "status": "STOPPED", "stopped": True}
            return {**result, "status": "STOP_FAILED", "reason": "未收到已关停回执"}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return {**result, "status": "STOP_FAILED", "reason": type(exc).__name__}

    def stop_all(self):
        """Stop all daemons spawned by this manager."""
        with self._lock:
            results = [self.stop_daemon(profile) for profile in list(self._managed)]
            if not self._managed and self._cleanup_registered:
                atexit.unregister(self.stop_all)
                self._cleanup_registered = False
            return results


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "stop-owned":
        sys.path.insert(0, str(SCRIPTS))
        from flow_runner import stop_video_daemon

        pid = int(sys.argv[3])
        if pid <= 0 or not sys.argv[4]:
            raise SystemExit(2)
        receipt = stop_video_daemon(Path(sys.argv[2]), expected_pid=pid, expected_launch_id=sys.argv[4])
        print(json.dumps({"stopped": receipt.get("stopped") is True}))
        raise SystemExit(0 if receipt.get("stopped") else 1)
    if len(sys.argv) not in {2, 3} or sys.argv[1] not in {"image", "video"}:
        raise SystemExit(2)
    try:
        snapshot = _snapshot(sys.argv[2] if len(sys.argv) == 3 else None, sys.argv[1])
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        raise SystemExit("本地 Flow 注册表不可读") from None
    print(json.dumps(snapshot, ensure_ascii=True, allow_nan=False))
