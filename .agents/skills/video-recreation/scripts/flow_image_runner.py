#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Flow（Ultra 5x · 0 积分 · 默认 4x）自动化生图与 4K 放大调度器 (flow_image_runner.py)
- 严格遵守工作区 flow-automation.md & flow-image-generation.md：默认 count=4（4 选 1，1 次提交仅占 1/8 WAF）、--ui-mode classic、零自动重试
- 共用全局单飞锁 (~/.gemini/gflow_single_flight.lock) 与双域流量守卫 (~/.gemini/gflow_traffic_ledger.json)
- 支持通用 image_jobs.json、视频复刻 P2 (video-recreation-p2)、AI 动漫 S2/S3 (anime-prompts)
- 完整四阶段闭环：1K 串行出图 -> Stage 2A Same Image Bug 门禁 -> Stage 2B Neon High 质检 -> Stage 3/4 定稿 4K 放大与对比验收
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from flow_image_adapters import (
    FLOW_ENTITY_ID_RE,
    SHA256_HEX_RE,
    _is_non_portrait_ref_path,
    _match_character_portrait_ref,
    _norm_path_key,
    apply_project_media_id_map,
    apply_project_media_reuse,
    cached_sha256_file,
    check_same_image_bug,
    commit_adapter_output,
    count_local_upload_refs,
    dedupe_character_local_refs,
    extract_character_registry,
    extract_prompt_mentions,
    is_media_uuid,
    load_anime_jobs,
    load_generic_jobs,
    load_gflow_db_project_media_map,
    load_p2_jobs,
    normalize_entity_names,
    resolve_effective_gflow_profile,
    sha256_file,
    validate_and_wave_jobs,
    validate_explicit_gflow_db,
)
from flow_image_qc import (
    build_pick_grid_sheet,
    build_qc_contact_sheets,
    build_upscale_compare_sheet,
    render_image_progress_md,
    write_manual_review_report,
)
from flow_traffic_guard import (
    AccountIsolationError,
    business_json,
    decode_gflow_failure,
    flow_subprocess_env,
    gflow_subprocess_args,
    image_ref_cap,
    is_waf_failure,
    needs_reconciliation,
    resolve_account_binding,
    resolve_global_dispatch_lock_path,
    resolve_profile_db_path,
    resolve_profile_ledger_path,
    inspect_global_dispatch_lock,
    verified_upscale_path,
    validate_upscale_local_file,
    run_doctor_checks,
    resolve_flow_runtime_env,
    DAEMON_IDLE_TIMEOUT,
    DAEMON_PAGE_MAX_AGE,
    DAEMON_PAGE_MAX_MINTS,
    DEFAULT_GLOBAL_LOCK_PATH,
    DEFAULT_IMAGE_MAX_PER_HOUR,
    DEFAULT_LEDGER_PATH,
    EXIT_AUTH_OR_CAPTCHA,
    EXIT_CONTENT_POLICY,
    EXIT_HARD_BLOCK,
    EXIT_MODEL_QUOTA,
    EXIT_OK,
    EXIT_SAME_IMAGE,
    EXIT_TRAFFIC_CAP,
    EXIT_UNCERTAIN_IN_FLIGHT,
    EXIT_VALIDATION_ERROR,
    GlobalDispatchLock,
    SingleFlightLock,
    flow_state_locks,
    TrafficGovernor,
    TrafficPolicy,
    append_jsonl,
    atomic_write_json,
    canonical_json_digest,
    classify_gflow_image_failure,
    image_quota_pool,
    count_verified_uuid_fallback_uploads,
    is_local_pre_submit_failure,
    is_upload_rate_limit,
    iso_now,
    load_json_safe,
    parse_retry_after_sec,
)


from flow_runner import (
    VideoDaemonSessionClient, VideoWarmSessionStartupError, _add_daemon_subcommands,
    _add_shared_policy_args, _explicit_cold_block, _extract_cli_profile, _flow_lock_path, _is_real_gflow_binary,
    _job_daemon_probe, _resolve_daemon_state_path, _select_session_mode,
    _session_telemetry, _shared_policy_options, _start_job_session, stop_video_daemon,
)

def _format_stderr_excerpt(stderr_str: str | None, *, head: int = 450, tail: int = 450) -> str:
    """保留 stderr 首行错误类型/触发动作与末尾上下文，避免 Playwright Call log 截断首行。"""
    text = str(stderr_str or "")
    if len(text) <= head + tail:
        return text
    omitted = len(text) - head - tail
    return f"{text[:head]}\n...[省略 {omitted} 字符]...\n{text[-tail:]}"


def find_gflow_bin(explicit: str = "") -> str:
    if explicit and Path(explicit).is_file():
        return str(Path(explicit).resolve())
    for cand in ("gflow", "gflow.exe"):
        found = shutil.which(cand)
        if found:
            return found
    uv_bin = Path.home() / ".local" / "bin" / "gflow.exe"
    return str(uv_bin) if uv_bin.is_file() else ""


def _resolve_gflow_venv_python(gflow_bin: str, explicit_python: str = "") -> Path | None:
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
                return cand.resolve()
        except OSError:
            continue
    return None


class WarmSessionStartupError(RuntimeError):
    def __init__(self, message: str, exit_code: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)
        self.stderr = stderr
        self.request_sent = False


class WarmSessionClient:
    """单波持久化 Chrome/FlowApiClient JSONL 长会话客户端（绝对保障 try/finally 关闭子进程）。"""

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

        eff_profile = resolve_effective_gflow_profile(profile)
        try:
            env = flow_subprocess_env(
                {"FLOW_WORKSPACE_LEDGER_PATH": str(ledger_path)},
                profile="" if mock_ipc else eff_profile,
                verify_egress=not mock_ipc,
            )
        except AccountIsolationError as exc:
            raise WarmSessionStartupError(str(exc), exit_code=EXIT_HARD_BLOCK) from exc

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
            raise WarmSessionStartupError(f"flow_session_worker 启动握手超时: {exc}", exit_code=9, stderr=self.stderr_tail()) from exc
        except EOFError as exc:
            rc = self._wait_exit_code(2.0)
            tail = self.stderr_tail()
            self.close()
            raise WarmSessionStartupError(f"flow_session_worker 提前退出 (exit={rc}): {tail}", exit_code=rc or 1, stderr=tail) from exc

        if not ready.get("ok") or ready.get("event") != "ready":
            rc = int(ready.get("exit_code") or self._wait_exit_code(2.0) or 1)
            msg = str(ready.get("stderr") or ready.get("error_type") or "worker ready 握手失败")
            self.close()
            raise WarmSessionStartupError(msg, exit_code=rc, stderr=msg)
        self.ready_info = ready
        self.calls_sent = 0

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

    def _read_json_line(self, timeout: float, *, strict: bool = False) -> dict[str, Any]:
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
                if strict:
                    raise ValueError("worker IPC 返回了非对象响应")
            except json.JSONDecodeError:
                if strict:
                    raise
                self._stderr_lines.append(f"[non-json stdout] {s[:200]}")

    def generate(self, payload: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
        return self._send_op("generate", payload, timeout)

    def upscale_image(self, payload: dict[str, Any], timeout: int = 420) -> dict[str, Any]:
        return self._send_op("upscale_image", payload, timeout)

    def _send_op(self, op: str, payload: dict[str, Any], timeout: int) -> dict[str, Any]:
        if self._closed or self.proc is None or self.proc.stdin is None:
            return {
                "ok": False, "exit_code": 1, "stderr": "WarmSessionClient is closed",
                "request_sent": False, "session_dead": True,
            }
        msg = json.dumps({**payload, "op": op}, ensure_ascii=False) + "\n"
        sent = None
        try:
            self.proc.stdin.write(msg)
            self.proc.stdin.flush()
            sent = True
            self.calls_sent += 1
            return self._read_json_line(float(timeout), strict=True)
        except TimeoutError as exc:
            raise subprocess.TimeoutExpired(self.cmd, timeout) from exc
        except (EOFError, OSError, ValueError) as exc:
            rc = self._wait_exit_code(2.0)
            return {
                "ok": False,
                "exit_code": (rc or 1) if sent else 1,
                "stderr": f"worker 未能返回有效回执 (exit={rc}): {exc}\n{self.stderr_tail()}",
                "request_sent": sent,
                "next_action": "reconcile",
                "session_dead": True,
            }

    def close(self, force_stop: bool = False) -> dict[str, Any]:
        if self._closed:
            return {"ok": True, "stopped": True, "was_running": False}
        self._closed = True
        proc = self.proc
        if proc is None:
            return {"ok": True, "stopped": True, "was_running": False}
        still_alive = False
        try:
            if proc.poll() is None and proc.stdin is not None:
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
                    with contextlib.suppress(Exception):
                        proc.terminate()
                    try:
                        proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(Exception):
                            proc.kill()
                        with contextlib.suppress(Exception):
                            proc.wait(timeout=3.0)
            still_alive = proc.poll() is None
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(Exception):
                        stream.close()
            self.proc = None
        return {"ok": not still_alive, "stopped": not still_alive, "was_running": True}

    def __enter__(self) -> "WarmSessionClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _run_gflow(
    gflow_bin: str,
    args: list[str],
    timeout: int = 420,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    real = _is_real_gflow_binary(gflow_bin)
    needs_network_isolation = real and args != ["--version"] and args[:2] != ["auth", "list"]
    eff_profile = resolve_effective_gflow_profile(_extract_cli_profile(args)) if needs_network_isolation else ""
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
        env=env,
    )


def _is_structlog_dict(obj: Any) -> bool:
    return isinstance(obj, dict) and {"event", "level", "timestamp"}.issubset(obj.keys())


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    s = (stdout or "").strip()
    if not s:
        return {}
    dec = json.JSONDecoder()
    objs: list[Any] = []
    idx = 0
    while idx < len(s):
        m_pos = min((p for p in (s.find("{", idx), s.find("[", idx)) if p != -1), default=-1)
        if m_pos == -1:
            break
        try:
            obj, end = dec.raw_decode(s, m_pos)
            objs.append(obj)
            idx = end
        except json.JSONDecodeError:
            idx = m_pos + 1
    for obj in reversed(objs):
        if isinstance(obj, dict) and not _is_structlog_dict(obj):
            return obj
    return {}


def _extract_images_meta(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """从 gflow image t2i/i2i --json 载荷中提取全部候选图列表与 project_id。"""
    if not isinstance(payload, dict):
        return [], ""
    proj_id = str(payload.get("project_id") or payload.get("projectId") or "").strip()
    images_raw = payload.get("images") or []
    out: list[dict[str, Any]] = []
    if isinstance(images_raw, list):
        for idx, im in enumerate(images_raw, start=1):
            if not isinstance(im, dict):
                continue
            mid = str(im.get("media_name") or im.get("media_id") or im.get("mediaId") or "").strip()
            lp = str(im.get("local_path") or im.get("path") or "").strip()
            out.append({"index": idx, "media_id": mid, "local_path": lp, "seed": im.get("seed")})
    if not out:
        mid0 = str(payload.get("media_name") or payload.get("media_id") or "").strip()
        if mid0:
            out.append({"index": 1, "media_id": mid0, "local_path": "", "seed": None})
    return out, proj_id


def _extract_image_meta(payload: dict[str, Any]) -> tuple[str, str, str]:
    """兼容辅助：提取首张图 (media_id, project_id, local_path)。"""
    imgs, proj_id = _extract_images_meta(payload)
    if imgs:
        return imgs[0]["media_id"], proj_id, imgs[0]["local_path"]
    return "", proj_id, ""


def _work_paths(work_dir: Path) -> dict[str, Path]:
    wd = Path(work_dir).resolve()
    return {
        "work_dir": wd,
        "plan_path": wd / "flow_image_plan.json",
        "state_path": wd / "flow_image_state.json",
        "log_path": wd / "flow_image_log.jsonl",
        "progress_md": wd / "flow_image_progress.md",
        "qc_dir": wd / "qc_review",
        "pick_dir": wd / "pick_grids",
        "compare_dir": wd / "upscale_compare",
        "lock_path": DEFAULT_GLOBAL_LOCK_PATH,
    }


def _load_state(path: Path) -> dict[str, Any]:
    raw = load_json_safe(path, default=None)
    if not isinstance(raw, dict):
        return {
            "version": 1,
            "flow_project_id": "",
            "flow_project_count": 0,
            "flow_project_tiles": 0,
            "flow_project_history": [],
            "jobs": {},
        }
    raw.setdefault("flow_project_id", "")
    raw.setdefault("flow_project_count", 0)
    if "flow_project_tiles" not in raw:
        raw["flow_project_tiles"] = int(raw.get("flow_project_count") or 0)
    raw.setdefault("flow_project_history", [])
    raw.setdefault("jobs", {})
    return raw


def _materialize_image_file(src: Path, dst: Path) -> None:
    """确保落盘图像文件头与目标后缀一致（杜绝 gflow JPEG 字节伪装成 .png 的隐患）。"""
    src_p = Path(src).resolve()
    dst_p = Path(dst).resolve()
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    ext = dst_p.suffix.lower()
    try:
        head = src_p.read_bytes()[:16]
    except OSError:
        if src_p != dst_p:
            shutil.copy2(src_p, dst_p)
        return
    is_png = head.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpg = head.startswith(b"\xff\xd8\xff")
    need_convert = (ext == ".png" and not is_png) or (ext in (".jpg", ".jpeg") and not is_jpg)
    if need_convert:
        try:
            from PIL import Image
            tmp_out = dst_p.with_name(f".{dst_p.stem}.mat_tmp{dst_p.suffix}")
            with Image.open(src_p) as im:
                if ext == ".png":
                    im.save(tmp_out, format="PNG")
                else:
                    im.convert("RGB").save(tmp_out, format="JPEG", quality=95, subsampling=0)
            os.replace(tmp_out, dst_p)
            return
        except Exception:
            pass
    if src_p != dst_p:
        shutil.copy2(src_p, dst_p)


def _can_downgrade_to_nano2(job: dict[str, Any]) -> bool:
    """双池智能路由：auto 模式下仅 normal 镜在主池（nano3/nano-pro）触顶时自动切 nano2，hero 镜严守主池挂起等次日。"""
    fb = str(job.get("fallback_policy") or "strict").strip().lower()
    prio = str(job.get("priority") or "normal").strip().lower()
    return fb == "downgrade_to_nano2" or (fb == "auto" and prio != "hero")


def _trip_image_rate_limit_breaker(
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
    return TrafficPolicy(
        image_min_gap_sec=float(getattr(args, "min_gap_sec", 35.0)),
        image_waf_recovery_gap_sec=float(getattr(args, "waf_recovery_gap_sec", 60.0)),
        image_rate_cooldown_sec=float(getattr(args, "rate_cooldown_sec", 2100.0)),
        image_nano3_daily_cap=int(getattr(args, "nano3_daily_cap", 560)),
        image_pro_daily_cap=int(getattr(args, "pro_daily_cap", 480)),
        image_nano2_shared_daily_cap=int(getattr(args, "nano2_daily_cap", 960)),
        image_upscale_2k_daily_cap=int(getattr(args, "upscale_2k_cap", 460)),
        image_upscale_4k_daily_cap=int(getattr(args, "upscale_4k_cap", 100)),
        block_peak_hours=bool(getattr(args, "block_peak", False)),
        apply_peak_slowdown=bool(getattr(args, "apply_peak_slowdown", False)),
        max_recaptcha_per_window=int(getattr(args, "max_recaptcha_10m", 8)),
        image_max_per_hour=int(getattr(args, "max_per_hour", DEFAULT_IMAGE_MAX_PER_HOUR)),
        image_s2s_gap_sec=float(getattr(args, "s2s_gap_sec", 60.0)),
        image_s2s_recovery_gap_sec=float(getattr(args, "s2s_recovery_gap_sec", 80.0)),
        image_finish_floor_sec=float(getattr(args, "finish_floor_sec", 15.0)),
        image_i2i_extra_gap_min_sec=float(getattr(args, "i2i_extra_gap_min", 15.0)),
        image_i2i_extra_gap_max_sec=float(getattr(args, "i2i_extra_gap_max", 25.0)),
        image_pack_switch_rest_min_sec=float(getattr(args, "wave_rest_min", 240.0)),
        image_pack_switch_rest_max_sec=max(
            float(getattr(args, "wave_rest_min", 240.0)),
            float(getattr(args, "wave_rest_max", 360.0)),
        ),
        image_daily_heat_rest_every=int(getattr(args, "daily_heat_rest_every", 0)),
        character_setup_cooldown_sec=float(getattr(args, "char_cooldown_sec", 900.0)),
        **_shared_policy_options(args),
    )


def _image_session_mode(args, gflow_bin, governor, operation, *, profile: str | None = None):
    mode = _select_session_mode(args, gflow_bin, None, operation, auto_mode="daemon")
    if mode != "cold":
        daemon = _job_daemon_probe(args, governor, profile=profile)
        return _select_session_mode(args, gflow_bin, daemon, operation, auto_mode="daemon")
    return mode


def _describe_image_session_mode(args, gflow_bin, governor, operation="generate_image", *, profile: str) -> tuple[str, Path | None, str]:
    # Local diagnostics describe configuration without contacting a running browser.
    local_args = argparse.Namespace(**{**vars(args), "dry_run": True})
    mode = _image_session_mode(local_args, gflow_bin, governor, operation, profile=profile)
    python = _resolve_gflow_venv_python(gflow_bin, getattr(args, "gflow_python", ""))
    return mode, python, f"本地配置 {getattr(args, 'session_mode', 'auto')}，会话模式 {mode}"


def _start_image_session(args, mode, gflow_bin, governor, policy, operation, out_dir, *, profile: str | None = None):
    return _start_job_session(
        args, mode, gflow_bin, governor, policy, operation, out_dir,
        profile=profile,
        warm_factory=WarmSessionClient, warm_script=Path(__file__).with_name("flow_session_worker.py"),
        warm_engine="playwright" if operation == "upscale_image" else None,
    )


def _plan_explicit_profile(plan: dict[str, Any]) -> str:
    sources = plan.get("sources")
    return str(sources.get("explicit_profile") or "").strip() if isinstance(sources, dict) else ""


def _get_governor(args: argparse.Namespace, *, profile: str | None = None) -> TrafficGovernor:
    if profile is None:
        profile = resolve_effective_gflow_profile(getattr(args, "profile", ""))
    lp = resolve_profile_ledger_path(profile, getattr(args, "ledger_path", ""))
    return TrafficGovernor(lp, profile=profile)


def cmd_doctor(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(args.gflow_bin)
    eff_profile = resolve_effective_gflow_profile(getattr(args, "profile", ""))
    governor = _get_governor(args, profile=eff_profile)
    binding = resolve_account_binding(eff_profile)
    session_mode, worker_py, reason = _describe_image_session_mode(args, gflow_bin, governor, profile=eff_profile)
    report: dict[str, Any] = {
        "gflow_bin": gflow_bin,
        "profile": eff_profile,
        "account_isolation": binding.to_dict() if binding is not None else {"isolated": False, "profile": eff_profile},
        "global_dispatch_lock": inspect_global_dispatch_lock(resolve_global_dispatch_lock_path(_flow_lock_path(args, governor, profile=eff_profile))),
        "session_mode": session_mode,
        "session_mode_reason": reason,
        "gflow_venv_python": str(worker_py or ""),
        "image_traffic": governor.summarize_image(_make_policy(args)),
        "local": {"status": "pass" if gflow_bin else "fail"},
    }
    if gflow_bin:
        ver = _run_gflow(gflow_bin, ["--version"], timeout=30)
        report["gflow_version"] = (ver.stdout or ver.stderr).strip()
        if ver.returncode:
            report["local"]["status"] = "fail"
    report.update(run_doctor_checks(
        governor, gflow_bin, eff_profile, _run_gflow, online=bool(getattr(args, "online", False)),
    ))
    report["ok"] = report["local"]["status"] == "pass" and all(
        report[key]["status"] != "fail" for key in ("auth_status", "credits_probe")
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return EXIT_OK if report["ok"] else 1


_PAGE_TELEMETRY_KEYS = ("page_mints", "page_rotations", "page_age_sec", "page_idle_sec", "page_rotated")


def _extract_page_telemetry(resp: dict[str, Any] | None, session_mode: str) -> dict[str, Any]:
    out: dict[str, Any] = {"session_mode": str(session_mode or "")}
    if not isinstance(resp, dict):
        out["page_telemetry_missing"] = True
        return out
    has_any = False
    for key in ("page_mints", "page_rotations"):
        if resp.get(key) is not None:
            out[key] = int(resp[key])
            has_any = True
    for key in ("page_age_sec", "page_idle_sec"):
        if resp.get(key) is not None:
            out[key] = round(float(resp[key]), 1)
            has_any = True
    if "page_rotated" in resp and resp.get("page_rotated") is not None:
        out["page_rotated"] = bool(resp["page_rotated"])
        has_any = True
    out["page_telemetry_missing"] = not has_any
    return out


def _clear_stale_page_telemetry(state: dict[str, Any], session_mode: str = "") -> None:
    """在会话切换、启动失败或无新页签回执时清除顶层陈旧页签数值，避免 status 展示旧会话数据。"""
    if session_mode:
        state["session_mode"] = str(session_mode)
    for key in _PAGE_TELEMETRY_KEYS:
        state[key] = None
    state["page_telemetry_missing"] = True


def _record_state_page_telemetry(
    state: dict[str, Any],
    page_info: dict[str, Any],
    *,
    clear_missing: bool = True,
) -> None:
    """按最新回执整组替换顶层页签遥测快照（无回执或字段缺失时清零旧值，杜绝跨实例/失败残留）。"""
    if not page_info:
        if clear_missing:
            _clear_stale_page_telemetry(state)
        return
    if page_info.get("session_mode"):
        state["session_mode"] = str(page_info["session_mode"])
    missing = bool(page_info.get("page_telemetry_missing", False))
    if missing:
        if clear_missing:
            for key in _PAGE_TELEMETRY_KEYS:
                state[key] = None
            state["page_telemetry_missing"] = True
        return
    state["page_telemetry_missing"] = False
    for key in _PAGE_TELEMETRY_KEYS:
        state[key] = page_info.get(key)


def _collect_character_registry_sources(
    args: argparse.Namespace,
    meta: dict[str, Any] | None,
    work_dir: Path,
    *,
    target_project_id: str = "",
    media_map: dict[str, Any] | None = None,
    plan_registry: Any = None,
    character_registry_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []

    def _extend_from(src: Any) -> None:
        if src:
            combined.extend(extract_character_registry(src, target_project_id=target_project_id))

    if plan_registry:
        _extend_from(plan_registry)
    reg_path = character_registry_path if character_registry_path is not None else getattr(args, "character_registry", None)
    if reg_path:
        reg_data = load_json_safe(reg_path, default=None)
        if reg_data is not None:
            _extend_from(reg_data)
    if isinstance(meta, dict):
        _extend_from(meta)
    if isinstance(media_map, dict):
        _extend_from(media_map)
    for cand in (work_dir / "flow_project_index.json", work_dir.parent / "flow_project_index.json"):
        if cand.is_file():
            idx_data = load_json_safe(cand, default=None)
            if idx_data is not None:
                _extend_from(idx_data)
    return combined


_STALE_GRID_UUID_RE = re.compile(
    r"image\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"\s+is\s+not\s+in\s+this\s+project'?s\s+grid",
    re.IGNORECASE,
)


def extract_stale_grid_media_ids(*texts: str) -> list[str]:
    """从 gflow 报错文本中提取跌出项目网格的失效站内 UUID（去重小写）。"""
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _STALE_GRID_UUID_RE.finditer(str(text)):
            mid = match.group(1).strip().lower()
            if mid and mid not in seen:
                seen.add(mid)
                found.append(mid)
    return found


def _get_project_stale_media_ids(state: dict[str, Any], project_id: str) -> set[str]:
    """读取 state 中该项目已登记的失效站内 UUID 排除集。"""
    target = str(project_id or "").strip()
    if not target or not isinstance(state, dict):
        return set()
    raw = state.get("stale_media_uuids")
    if not isinstance(raw, dict):
        return set()
    bucket = raw.get(target)
    if not isinstance(bucket, list):
        return set()
    return {str(x or "").strip().lower() for x in bucket if str(x or "").strip()}


def _record_stale_grid_media_ids(state: dict[str, Any], project_id: str, media_ids: list[str]) -> list[str]:
    """将跌出项目网格的 UUID 持久化写入 state['stale_media_uuids'][project_id]，返回新增列表。"""
    target = str(project_id or "").strip()
    if not target or not media_ids or not isinstance(state, dict):
        return []
    store = state.setdefault("stale_media_uuids", {})
    if not isinstance(store, dict):
        store = {}
        state["stale_media_uuids"] = store
    existing = {str(x or "").strip().lower() for x in (store.get(target) or []) if str(x or "").strip()}
    added: list[str] = []
    for mid in media_ids:
        clean = str(mid or "").strip().lower()
        if clean and clean not in existing:
            existing.add(clean)
            added.append(clean)
    if added:
        store[target] = sorted(existing)
    return added


def _prepare_runtime_media_map(
    state: dict[str, Any],
    extra_map: dict[str, Any] | None,
    target_project_id: str,
    *,
    expected_profile: str = "",
) -> dict[str, Any]:
    """仅索引 status==DONE 且 project_id/profile/SHA-256 明确匹配目标项目的运行态产物，绝不认领无主或空 profile 条目。"""
    target = str(target_project_id or "").strip()
    if not target:
        return {}
    eff_prof = str(expected_profile or "").strip()
    merged_jobs: dict[str, Any] = {}
    if isinstance(state.get("jobs"), dict):
        for jid, info in state["jobs"].items():
            if not isinstance(info, dict):
                continue
            if str(info.get("status") or "").strip().upper() != "DONE":
                continue
            if str(info.get("project_id") or "").strip() != target:
                continue
            info_prof = str(info.get("profile") or "").strip()
            if eff_prof and info_prof != eff_prof:
                continue
            merged_jobs[f"state::{jid}"] = info
    merged_map: dict[str, str] = {}
    merged_sha: dict[str, str] = {}
    has_explicit_static = False
    if isinstance(extra_map, dict):
        src_proj = str(extra_map.get("project_id") or extra_map.get("flow_project_id") or "").strip()
        extra_prof = str(extra_map.get("profile") or "").strip()
        extra_prof_ok = (not eff_prof) or (not extra_prof) or (extra_prof == eff_prof)
        if src_proj == target and extra_prof_ok:
            raw_m = extra_map.get("media_id_map", extra_map.get("map", extra_map))
            if isinstance(raw_m, dict):
                for k, v in raw_m.items():
                    if isinstance(k, str) and isinstance(v, str):
                        merged_map[k] = v
                if merged_map:
                    has_explicit_static = True
            raw_s = extra_map.get("sha256_map") or extra_map.get("by_sha256")
            if isinstance(raw_s, dict):
                for k, v in raw_s.items():
                    if isinstance(k, str) and isinstance(v, str):
                        merged_sha[k] = v
        if isinstance(extra_map.get("jobs"), dict):
            for jid, info in extra_map["jobs"].items():
                if not isinstance(info, dict):
                    continue
                if str(info.get("status") or "").strip().upper() != "DONE":
                    continue
                ent_pid = str(info.get("project_id") or "").strip()
                if ent_pid != target:
                    continue
                ent_prof = str(info.get("profile") or "").strip()
                if eff_prof and ent_prof != eff_prof:
                    continue
                merged_jobs[f"extra::{jid}"] = info
    return {
        "project_id": target,
        "source": "runtime_state",
        "_strict_job_project_id": True,
        "_expected_profile": eff_prof,
        "_allow_explicit_static_map": has_explicit_static,
        "map": merged_map,
        "sha256_map": merged_sha,
        "jobs": merged_jobs,
    }


def cmd_plan(args: argparse.Namespace) -> int:
    paths = _work_paths(Path(args.work_dir))
    paths["work_dir"].mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.out_dir).resolve() if args.out_dir else (paths["work_dir"] / "images")
    adapter = args.adapter

    if adapter == "generic":
        raw_jobs, meta = load_generic_jobs(
            Path(args.jobs_file), out_dir, args.model, args.aspect, args.fallback_policy, args.count
        )
    elif adapter == "video-recreation-p2":
        raw_jobs, meta = load_p2_jobs(Path(args.jobs_file), args.model, args.fallback_policy, args.count,
                                      project_root=getattr(args, "project_root", None))
    elif adapter == "anime-prompts":
        raw_jobs, meta = load_anime_jobs(Path(args.source_dir), args.model, args.aspect, args.fallback_policy, args.count)
    else:
        print(f"未知适配器: {adapter}", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    target_project = args.project_id or str(meta.get("project_id") or "")
    explicit_plan_profile = str(getattr(args, "profile", "") or "").strip()
    effective_profile = resolve_effective_gflow_profile(explicit_plan_profile)
    raw_char_reg = getattr(args, "character_registry", None)
    norm_char_reg = ""
    if raw_char_reg:
        resolved_cr = Path(raw_char_reg).expanduser().resolve()
        loaded_cr = load_json_safe(resolved_cr, default=None)
        if not resolved_cr.is_file() or not isinstance(loaded_cr, (dict, list)):
            print(f"角色注册表缺失或格式错误: {raw_char_reg}", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        norm_char_reg = str(resolved_cr)
    media_map: dict[str, Any] | None = None
    norm_media_map = ""
    if getattr(args, "reuse_project_media_map", None):
        resolved_rm = Path(args.reuse_project_media_map).expanduser().resolve()
        loaded_map = load_json_safe(resolved_rm, default=None)
        if not resolved_rm.is_file() or not isinstance(loaded_map, dict):
            print("项目媒体映射缺失或格式错误", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        media_map = loaded_map
        norm_media_map = str(resolved_rm)
    raw_plan_db = str(getattr(args, "gflow_db", "") or "").strip()
    if raw_plan_db:
        if raw_plan_db.lower() in {"none", "off", "disable", "disabled"}:
            norm_plan_db = raw_plan_db.lower()
        else:
            norm_plan_db = str(Path(raw_plan_db).expanduser().resolve())
    else:
        norm_plan_db = ""
    plan_no_db_reuse = bool(getattr(args, "no_gflow_db_reuse", False))
    use_gflow_db = (not plan_no_db_reuse) and (norm_plan_db not in {"none", "off", "disable", "disabled"})
    if use_gflow_db and norm_plan_db:
        ok_db, err_db = validate_explicit_gflow_db(norm_plan_db)
        if not ok_db:
            print(err_db, file=sys.stderr)
            return EXIT_VALIDATION_ERROR
    keep_char_refs = bool(getattr(args, "keep_character_local_refs", False))
    # 规划转换前为每条任务锁定规范原始输入（确保 run 阶段 --keep-character-local-refs / --no-gflow-db-reuse / 跨项目切换 100% 可逆）
    seeded_jobs: list[dict[str, Any]] = []
    for raw_j in raw_jobs:
        j_meta = dict(raw_j.get("meta") or {})
        raw_refs_field = raw_j.get("refs") if raw_j.get("refs") is not None else (raw_j.get("reference_images") or [])
        j_meta.setdefault("canonical_refs", [str(r).strip() for r in raw_refs_field if str(r).strip()])
        j_meta.setdefault(
            "canonical_reference_entities",
            [str(x).strip() for x in (raw_j.get("reference_entities") or []) if str(x).strip()],
        )
        j_meta.setdefault(
            "canonical_reference_entity_names",
            normalize_entity_names(raw_j.get("reference_entity_names") or []),
        )
        j_meta["plan_project_id"] = target_project
        seeded_jobs.append({**raw_j, "meta": j_meta})
    raw_jobs = seeded_jobs
    plan_sha_cache: dict[Any, str] = {}
    char_registry = _collect_character_registry_sources(
        args, meta, paths["work_dir"], target_project_id=target_project, media_map=media_map,
        character_registry_path=norm_char_reg or None,
    )
    raw_jobs = dedupe_character_local_refs(
        raw_jobs,
        character_registry=char_registry,
        target_project_id=target_project,
        keep_character_local_refs=keep_char_refs,
        emit_log=True,
        sha_cache=plan_sha_cache,
    )
    plan_auto_db = resolve_profile_db_path(effective_profile) if (use_gflow_db and not norm_plan_db) else None
    raw_jobs = apply_project_media_reuse(
        raw_jobs,
        target_project,
        media_id_map=media_map,
        db_path=norm_plan_db or (str(plan_auto_db) if plan_auto_db else ""),
        profile=effective_profile,
        use_gflow_db=use_gflow_db,
        emit_log=True,
        sha_cache=plan_sha_cache,
    )
    if getattr(args, "thinking_level", None):
        raw_jobs = [{**job, "thinking_level": args.thinking_level} for job in raw_jobs]

    ok, errors, norm_jobs = validate_and_wave_jobs(
        raw_jobs,
        batch_size=args.batch_size,
        strict_missing_refs=not args.allow_missing_refs,
        normal_count=int(getattr(args, "normal_count", 0) or 0),
        group_by_refs=bool(getattr(args, "group_by_refs", True)),
    )
    plan = {
        "ok": ok,
        "created_at": iso_now(),
        "adapter": adapter,
        "project_id": target_project,
        "project_name": args.project_name or str(meta.get("project_name") or ""),
        "batch_size": max(1, min(8, int(args.batch_size))),
        "normal_count": int(getattr(args, "normal_count", 0) or 0),
        "group_by_refs": bool(getattr(args, "group_by_refs", True)),
        "keep_character_local_refs": keep_char_refs,
        "sources": {
            "character_registry": norm_char_reg,
            "reuse_project_media_map": norm_media_map,
            "gflow_db": norm_plan_db,
            "no_gflow_db_reuse": plan_no_db_reuse,
            "explicit_profile": explicit_plan_profile,
            "profile": effective_profile,
        },
        "meta": meta,
        "errors": errors,
        "jobs": norm_jobs,
    }
    with SingleFlightLock(paths["state_path"].with_suffix(".lock").resolve()):
        atomic_write_json(paths["plan_path"], plan)
        state = _load_state(paths["state_path"])
        gov = _get_governor(args, profile=effective_profile)
        policy = _make_policy(args)
        render_image_progress_md(plan, state, gov.summarize_image(policy), paths["progress_md"])
    print(json.dumps({
        "ok": ok,
        "plan_path": str(paths["plan_path"]),
        "progress_md": str(paths["progress_md"]),
        "total_jobs": len(norm_jobs),
        "waves": sorted({int(j["wave_id"]) for j in norm_jobs}),
        "errors": errors,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK if ok else EXIT_VALIDATION_ERROR



def _build_gflow_image_args(
    job: dict[str, Any],
    model: str,
    project_id: str = "",
    project_name: str = "",
    profile: str = "",
) -> list[str]:
    """严格按 gflow-cli v0.110.0+ --help 契约构造 image t2i/i2i 参数（新版 flow.google.com 默认 4x = 1 POST / 1 token，支持 1-4）。"""
    subcmd = "i2i" if job.get("refs") else "t2i"
    cnt = max(1, min(4, int(job.get("count") or 4)))
    out_file = Path(job["out_file"]).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "image", subcmd,
        "--model", model,
        "--aspect", str(job["aspect"]),
        "-n", str(cnt),
        "--ui-mode", "classic",
        "--browser-visibility", "headed",
        "--transport", "ui_automation",
        "--out-file", str(out_file),
        "--json",
    ]
    if job.get("thinking_level") in ("low", "medium", "high"):
        cmd.extend(["--thinking-level", job["thinking_level"]])
    if profile:
        cmd.extend(["--profile", profile])
    if project_id:
        cmd.extend(["--project", project_id])
    elif project_name:
        cmd.extend(["--project-name", project_name])
    if subcmd == "i2i":
        for ref in job.get("refs") or []:
            cmd.extend(["--ref", str(ref)])
    ent_ids = [str(x).strip() for x in (job.get("reference_entities") or []) if str(x).strip()]
    ent_names = normalize_entity_names(job.get("reference_entity_names") or [])
    for idx_e, eid in enumerate(ent_ids):
        cmd.extend(["--reference-entity", eid])
        if idx_e < len(ent_names):
            cmd.extend(["--reference-entity-name", ent_names[idx_e]])
    cmd.append(str(job["prompt"]))
    return cmd


def _calc_gap_sleep(
    summary: dict[str, Any],
    wait_sec: float,
    is_first_in_run: bool,
    now_ts: float | None = None,
    has_uploads: bool = False,
) -> float:
    last_submit_ts = float(summary.get("last_submit_ts") or summary.get("last_submit_start_ts") or 0.0)
    last_finish_ts = float(summary.get("last_ts") or 0.0)
    has_prior_record = (last_submit_ts > 0.0) or (last_finish_ts > 0.0)
    if is_first_in_run and not has_prior_record:
        return max(0.0, float(wait_sec))

    t_now = time.time() if now_ts is None else float(now_ts)
    eff_s2s = float(summary.get("effective_s2s_gap_sec") or 60.0)
    eff_floor = float(summary.get("effective_finish_floor_sec") or 0.0)
    if summary.get("recent_waf_recovery"):
        s2s_target = random.uniform(max(eff_s2s, 80.0), max(eff_s2s + 30.0, 110.0))
        floor_lo = max(eff_floor, 20.0)
        floor_target = random.uniform(floor_lo, max(floor_lo + 10.0, 30.0))
    elif summary.get("apply_peak_slowdown") and summary.get("is_peak_hours"):
        s2s_target = random.uniform(max(eff_s2s, 75.0), 105.0)
        floor_lo = max(eff_floor, 20.0)
        floor_target = random.uniform(floor_lo, max(floor_lo + 15.0, 35.0))
    else:
        s2s_target = random.uniform(max(eff_s2s, 60.0), max(eff_s2s + 20.0, 80.0))
        floor_lo = max(eff_floor, 15.0)
        floor_target = random.uniform(floor_lo, max(floor_lo + 7.0, 22.0))

    if has_uploads:
        extra_lo = max(0.0, float(summary.get("image_i2i_extra_gap_min_sec", 15.0)))
        extra_hi = max(extra_lo, float(summary.get("image_i2i_extra_gap_max_sec", 25.0)))
        if extra_hi > 0.0:
            extra = random.uniform(extra_lo, extra_hi)
            s2s_target += extra
            floor_target += extra

    if last_submit_ts > 0.0:
        s2s_remain = max(0.0, s2s_target - max(0.0, t_now - last_submit_ts))
    elif has_prior_record:
        s2s_remain = 0.0
    else:
        s2s_remain = s2s_target

    if last_finish_ts > 0.0:
        floor_remain = max(0.0, floor_target - max(0.0, t_now - last_finish_ts))
    elif last_submit_ts > 0.0:
        eff_min_gap = float(summary.get("effective_min_gap_sec") or 35.0)
        gap_wait = float(summary.get("min_gap_wait_sec") or 0.0)
        if gap_wait > 0.0:
            elapsed_finish = max(0.0, eff_min_gap - gap_wait)
            floor_remain = max(0.0, floor_target - elapsed_finish)
        else:
            floor_remain = float(summary.get("finish_floor_wait_sec") or 0.0)
    else:
        floor_remain = floor_target

    probe_remain = 0.0
    if summary.get("in_waf_probe_phase") and int(summary.get("post_waf_ok_count") or 0) > 0:
        lo = float(summary.get("waf_probe_gap_min_sec", 180.0))
        hi = max(lo, float(summary.get("waf_probe_gap_max_sec", 300.0)))
        elapsed = max(0.0, t_now - (last_finish_ts or last_submit_ts)) if has_prior_record else 0.0
        probe_remain = max(0.0, random.uniform(lo, hi) - elapsed)
    pack_switch_remain = 0.0
    if summary.get("pack_switch_detected"):
        p_lo = float(summary.get("effective_pack_switch_rest_min_sec") or 0.0)
        p_hi = max(p_lo, float(summary.get("effective_pack_switch_rest_max_sec") or p_lo))
        prev_img_ts = float(summary.get("last_image_finish_ts") or last_finish_ts or 0.0)
        if p_hi > 0.0 and prev_img_ts > 0.0:
            elapsed_pack = max(0.0, t_now - prev_img_ts)
            pack_switch_remain = max(0.0, random.uniform(p_lo, p_hi) - elapsed_pack)
    new_project_heat_remain = 0.0
    if summary.get("new_project_heat_rest_due"):
        np_lo = float(summary.get("effective_new_project_heat_rest_min_sec") or 0.0)
        np_hi = max(np_lo, float(summary.get("effective_new_project_heat_rest_max_sec") or np_lo))
        prev_img_ts = float(summary.get("last_image_finish_ts") or last_finish_ts or 0.0)
        if np_hi > 0.0 and prev_img_ts > 0.0:
            elapsed_np = max(0.0, t_now - prev_img_ts)
            new_project_heat_remain = max(0.0, random.uniform(np_lo, np_hi) - elapsed_np)
    return max(float(wait_sec), s2s_remain, floor_remain, probe_remain, pack_switch_remain, new_project_heat_remain)


def _persist_progress(paths: dict[str, Path], plan: dict[str, Any], state: dict[str, Any], gov: TrafficGovernor, policy: TrafficPolicy) -> None:
    atomic_write_json(paths["state_path"], state)
    render_image_progress_md(plan, state, gov.summarize_image(policy), paths["progress_md"])


def _job_for_project(
    job: dict[str, Any],
    project_id: str,
    *,
    keep_character_local_refs: bool = False,
    use_gflow_db: bool = True,
    character_registry: list[dict[str, Any]] | None = None,
    source_character_registry: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """始终从规范原始输入还原 refs 并执行跨项目稳定键角色重绑定（保留名称占位、拒绝歧义盲绑、报告未解析项）。"""
    meta = dict(job.get("meta") or {})
    target = str(project_id or "").strip()
    plan_pid = str(meta.get("plan_project_id") or meta.get("reused_media_project_id") or "").strip()
    project_changed = bool(plan_pid and plan_pid != target)

    canonical_refs = meta.get("canonical_refs")
    if canonical_refs is None:
        if meta.get("pre_dedup_refs"):
            canonical_refs = list(meta["pre_dedup_refs"])
        elif meta.get("reused_media_original_refs"):
            canonical_refs = list(meta["reused_media_original_refs"])

    plan_deduped_refs = [x for x in (meta.get("deduped_character_refs") or []) if isinstance(x, dict)]
    new_job = dict(job)
    new_meta = dict(meta)
    # 只要记录了规范原始输入，运行时一律从规范原始输入重算（同项目续跑也重新验 SHA-256 / profile / DB，杜绝沿用陈旧 plan 缓存 UUID）
    if canonical_refs is not None:
        new_job["refs"] = list(canonical_refs)
        new_meta.pop("reused_media_refs", None)
        new_meta.pop("reused_media_match_by", None)
        new_meta.pop("reused_media_sources", None)
        new_meta.pop("reused_media_sha256s", None)
        new_meta.pop("reused_media_project_id", None)
        new_meta.pop("reused_media_original_refs", None)
        new_meta.pop("deduped_character_refs", None)
    elif meta.get("reused_media_refs") and meta.get("reused_media_project_id") != target:
        new_job["refs"] = list(meta["reused_media_original_refs"])
        new_meta.pop("reused_media_refs", None)
        new_meta.pop("reused_media_match_by", None)
        new_meta.pop("reused_media_sources", None)
        new_meta.pop("reused_media_sha256s", None)
        new_meta.pop("reused_media_project_id", None)
        new_meta.pop("reused_media_original_refs", None)

    orig_eids = [
        str(x).strip()
        for x in (
            meta.get("canonical_reference_entities")
            if meta.get("canonical_reference_entities") is not None
            else (job.get("reference_entities") or [])
        )
        if str(x).strip()
    ]
    orig_enames = normalize_entity_names(
        meta.get("canonical_reference_entity_names")
        if meta.get("canonical_reference_entity_names") is not None
        else (job.get("reference_entity_names") or [])
    )
    new_meta.pop("unresolved_character_bindings", None)
    new_meta.pop("character_entities_rebound_for_project", None)

    tgt_by_key_low: dict[str, list[dict[str, Any]]] = {}
    tgt_known_names: set[str] = set()
    for ent in (character_registry or []):
        eid_c = str(ent.get("entity_id") or "").strip()
        if not eid_c:
            continue
        keys_c = set(ent.get("names") or [])
        for fk in ("role_key", "display_name"):
            fv = str(ent.get(fk) or "").strip()
            if fv:
                keys_c.add(fv)
        for k in keys_c:
            kl = str(k).strip().lower()
            if kl:
                tgt_by_key_low.setdefault(kl, []).append(ent)
                tgt_known_names.add(str(k).strip())

    src_by_eid: dict[str, list[dict[str, Any]]] = {}
    src_known_names: set[str] = set()
    for ent in (source_character_registry or []):
        eid_s = str(ent.get("entity_id") or "").strip()
        if eid_s:
            src_by_eid.setdefault(eid_s, []).append(ent)
        for k in (ent.get("names") or []):
            ks = str(k).strip()
            if ks:
                src_known_names.add(ks)

    unresolved_entities: list[dict[str, Any]] = []
    if project_changed and orig_eids:
        rebound_eids: list[str] = []
        rebound_enames: list[str] = []
        for idx_e, old_eid in enumerate(orig_eids):
            orig_name = orig_enames[idx_e] if idx_e < len(orig_enames) else ""
            candidate_keys: list[str] = []
            if orig_name:
                candidate_keys.append(orig_name)
            for s_ent in src_by_eid.get(old_eid, []):
                for fk in ("role_key", "display_name"):
                    fv = str(s_ent.get(fk) or "").strip()
                    if fv and fv not in candidate_keys:
                        candidate_keys.append(fv)
                for sn in sorted(s_ent.get("names") or []):
                    sns = str(sn).strip()
                    if sns and sns not in candidate_keys:
                        candidate_keys.append(sns)
            matched_eids: dict[str, dict[str, Any]] = {}
            ambiguous = False
            if target and tgt_by_key_low:
                for ck in candidate_keys:
                    hits = tgt_by_key_low.get(ck.lower(), [])
                    distinct_hits = {
                        str(h.get("entity_id") or "").strip(): h
                        for h in hits
                        if str(h.get("entity_id") or "").strip()
                    }
                    if len(distinct_hits) == 1:
                        matched_eids.update(distinct_hits)
                    elif len(distinct_hits) > 1:
                        ambiguous = True
            if len(matched_eids) == 1 and not ambiguous:
                new_eid, tgt_ent = next(iter(matched_eids.items()))
                rebound_eids.append(new_eid)
                chosen_name = orig_name or str(tgt_ent.get("display_name") or "").strip()
                if chosen_name and any(ch.isspace() for ch in chosen_name):
                    chosen_name = ""
                rebound_enames.append(chosen_name)
            else:
                fb_norm_paths: set[str] = set()
                fb_hashes: set[str] = set()
                for s_ent in src_by_eid.get(old_eid, []):
                    for sp in (s_ent.get("paths") or ()):
                        if sp:
                            fb_norm_paths.add(str(sp))
                    for srp in (s_ent.get("raw_paths") or []):
                        srp_s = str(srp or "").strip()
                        if srp_s:
                            p_s = Path(srp_s)
                            fb_norm_paths.add(_norm_path_key(str(p_s.resolve()) if p_s.exists() else srp_s))
                    for sh in (s_ent.get("hashes") or ()):
                        if sh and SHA256_HEX_RE.fullmatch(str(sh).lower()):
                            fb_hashes.add(str(sh).lower())
                cand_low = {old_eid.lower(), *(ck.lower() for ck in candidate_keys if ck)}
                for d_item in plan_deduped_refs:
                    d_ref = str(d_item.get("ref") or "").strip()
                    d_ent = str(d_item.get("matched_entity") or "").strip().lower()
                    if d_ref and (d_ent in cand_low or len(orig_eids) == 1):
                        p_d = Path(d_ref)
                        fb_norm_paths.add(_norm_path_key(str(p_d.resolve()) if p_d.exists() else d_ref))
                        d_sha = str(d_item.get("sha256") or "").strip().lower()
                        if d_sha and SHA256_HEX_RE.fullmatch(d_sha):
                            fb_hashes.add(d_sha)
                unresolved_entities.append({
                    "old_entity_id": old_eid,
                    "orig_name": orig_name,
                    "candidate_keys": candidate_keys,
                    "fallback_norm_paths": sorted(fb_norm_paths),
                    "fallback_hashes": sorted(fb_hashes),
                    "reason": "ambiguous_in_target" if (ambiguous or len(matched_eids) > 1) else "not_found_in_target",
                })
        new_job["reference_entities"] = rebound_eids
        new_job["reference_entity_names"] = normalize_entity_names(rebound_enames)
        new_meta["character_entities_rebound_for_project"] = {
            "from_project_id": plan_pid,
            "to_project_id": target,
            "old_entities": orig_eids,
            "new_entities": rebound_eids,
            "unresolved_entities": unresolved_entities,
        }
    else:
        new_job["reference_entities"] = orig_eids
        new_job["reference_entity_names"] = orig_enames

    unresolved_mentions: list[dict[str, Any]] = []
    if project_changed:
        prompt_text = str(new_job.get("prompt") or "")
        all_prompt_mentions = extract_prompt_mentions(prompt_text)
        src_mentions = extract_prompt_mentions(prompt_text, known_names=src_known_names) if src_known_names else []
        checked_mentions = list(dict.fromkeys([*src_mentions, *all_prompt_mentions]))
        src_low = {s.lower() for s in src_known_names}
        for m in checked_mentions:
            hits = tgt_by_key_low.get(m.lower(), [])
            distinct_ids = {str(h.get("entity_id") or "").strip() for h in hits if str(h.get("entity_id") or "").strip()}
            if len(distinct_ids) == 1:
                continue
            reason_m = "ambiguous_in_target" if len(distinct_ids) > 1 else "not_found_in_target"
            unresolved_mentions.append({
                "mention": m,
                "known_in_source": m.lower() in src_low,
                "reason": reason_m,
            })

    if unresolved_entities or unresolved_mentions:
        new_meta["unresolved_character_bindings"] = {
            "from_project_id": plan_pid,
            "to_project_id": target,
            "entities": unresolved_entities,
            "mentions": unresolved_mentions,
        }

    new_job["subcmd"] = "i2i" if new_job.get("refs") else "t2i"
    new_job["meta"] = new_meta
    return new_job


def _validate_prepared_image_job(
    job: dict[str, Any],
    *,
    allow_missing_refs: bool = False,
) -> list[str]:
    """提交/干跑前校验还原重算后的最终生图输入（文件存在性、ref_cap、实体 ID/名称配对、跨项目未解析 @Name）。"""
    jid = str(job.get("job_id") or "").strip()
    errors: list[str] = []
    model = str(job.get("model") or "nano3")
    prompt = str(job.get("prompt") or "").strip()
    refs = [str(r).strip() for r in (job.get("refs") or []) if str(r).strip()]
    ent_ids = [str(x).strip() for x in (job.get("reference_entities") or []) if str(x).strip()]
    ent_names = normalize_entity_names(job.get("reference_entity_names") or [])

    if not allow_missing_refs:
        for r in refs:
            if not is_media_uuid(r) and not Path(r).is_file():
                errors.append(f"[{jid}] 运行时参考图不存在: {r}")

    invalid_eids = [eid for eid in ent_ids if not FLOW_ENTITY_ID_RE.fullmatch(eid)]
    if invalid_eids:
        errors.append(f"[{jid}] 非法 reference_entities ID {invalid_eids}")
    if ent_names and len(ent_names) > len(ent_ids):
        errors.append(f"[{jid}] reference_entity_names 数量 ({len(ent_names)}) 不能超过 reference_entities ({len(ent_ids)})")
    for name in ent_names:
        if name and any(ch.isspace() for ch in name):
            errors.append(f"[{jid}] 角色实体名 {name!r} 含空格")

    ref_cap = image_ref_cap(model)
    existing_names_low = {n.lower() for n in ent_names if n}
    extra_mentions = list(dict.fromkeys(
        m.lower() for m in extract_prompt_mentions(prompt) if m.lower() not in existing_names_low
    ))
    total_refs = len(refs) + len(ent_ids) + len(extra_mentions)
    if total_refs > ref_cap:
        errors.append(
            f"[{jid}] 最终参考图与角色实体总数 {total_refs} (refs={len(refs)}, entities={len(ent_ids)}, @mentions={len(extra_mentions)}) "
            f"超过 {model} 上限 {ref_cap}"
        )

    unresolved = (job.get("meta") or {}).get("unresolved_character_bindings") or {}
    reused_map = (job.get("meta") or {}).get("reused_media_refs") or {}

    def _local_portrait_matches_unresolved(local_path_str: str, u_ent: dict[str, Any]) -> bool:
        p_cand = Path(local_path_str)
        if not p_cand.is_file() or _is_non_portrait_ref_path(p_cand):
            return False
        fb_hashes = {
            str(h).strip().lower()
            for h in (u_ent.get("fallback_hashes") or ())
            if h and SHA256_HEX_RE.fullmatch(str(h).strip().lower())
        }
        if fb_hashes:
            cur_sha = sha256_file(p_cand).lower()
            return bool(cur_sha and cur_sha in fb_hashes)
        fb_paths = set(u_ent.get("fallback_norm_paths") or ())
        if fb_paths:
            return (
                _norm_path_key(str(p_cand.resolve())) in fb_paths
                or _norm_path_key(local_path_str) in fb_paths
            )
        return False

    missing_fallback_entities: list[str] = []
    for u_ent in (unresolved.get("entities") or []):
        if not isinstance(u_ent, dict):
            continue
        has_confirmed_fallback = False
        for r in refs:
            if is_media_uuid(r):
                r_low = r.lower()
                for orig_p, mapped_uid in reused_map.items():
                    if str(mapped_uid or "").strip().lower() == r_low and _local_portrait_matches_unresolved(str(orig_p), u_ent):
                        has_confirmed_fallback = True
                        break
            else:
                if _local_portrait_matches_unresolved(r, u_ent):
                    has_confirmed_fallback = True
            if has_confirmed_fallback:
                break
        if not has_confirmed_fallback:
            label_u = str(u_ent.get("orig_name") or u_ent.get("old_entity_id") or "<unknown>")
            missing_fallback_entities.append(label_u)

    if missing_fallback_entities:
        errors.append(
            f"[{jid}] 跨项目切换后显式角色实体 {missing_fallback_entities} 在目标项目 {unresolved.get('to_project_id') or '<new>'} "
            "无法唯一重绑定，且缺少确认可用的本地肖像替代引用，拒绝静默降级提交"
        )

    bad_mentions = [
        m.get("mention") for m in (unresolved.get("mentions") or [])
        if isinstance(m, dict) and m.get("mention")
    ]
    if bad_mentions:
        errors.append(
            f"[{jid}] 跨项目切换后 prompt 中的 @Name {bad_mentions} 在目标项目 {unresolved.get('to_project_id') or '<new>'} 无唯一对应实体，拒绝盲提交"
        )
    return errors


def cmd_run(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(args.gflow_bin)
    if _explicit_cold_block(args, gflow_bin):
        return EXIT_HARD_BLOCK

    paths = _work_paths(Path(args.work_dir))
    plan = load_json_safe(paths["plan_path"], default=None)
    if not isinstance(plan, dict) or not plan.get("ok"):
        print("未找到通过静态校验的 flow_image_plan.json，请先运行 plan 子命令。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    plan_digest = canonical_json_digest(plan)

    state = _load_state(paths["state_path"])
    st_jobs: dict[str, Any] = state["jobs"]
    initial_job_states = st_jobs

    def _needs_reconcile() -> bool:
        uncertain = [jid for jid, info in st_jobs.items() if (info or {}).get("status") == "IN_FLIGHT_UNCERTAIN"]
        if uncertain and not args.retry_uncertain:
            print(f"检测到未确认状态的在途任务 {uncertain}，请先核查本地输出与 Flow 历史后再决定是否加 --retry-uncertain。", file=sys.stderr)
            return True
        return False

    if _needs_reconcile():
        return EXIT_UNCERTAIN_IN_FLIGHT

    all_jobs: list[dict[str, Any]] = plan.get("jobs") or []
    only_ids = {x.strip() for x in (args.jobs or "").split(",") if x.strip()}
    skip_states = {"DONE", "UPSCALED", "CONTENT_POLICY", "SAME_IMAGE_SUSPECT"}

    def _eligible(j: dict[str, Any]) -> bool:
        jid = j["job_id"]
        if only_ids and jid not in only_ids:
            return False
        if args.wave is not None and int(j.get("wave_id", 1)) != int(args.wave):
            return False
        cur_st = str((st_jobs.get(jid) or {}).get("status") or "PENDING")
        if cur_st in skip_states:
            return args.force and st_jobs.get(jid) == initial_job_states.get(jid)
        return True

    selected = [j for j in all_jobs if _eligible(j)]
    if getattr(args, "thinking_level", None):
        selected = [{**job, "thinking_level": args.thinking_level} for job in selected]
    if args.wave is None and not only_ids and selected:
        waves_order: list[int] = []
        for j in selected:
            wid = int(j.get("wave_id", 1))
            if wid not in waves_order:
                waves_order.append(wid)
        allowed_waves = set(waves_order[: max(1, int(args.max_waves))])
        selected = [j for j in selected if int(j.get("wave_id", 1)) in allowed_waves]
    if args.limit and args.limit > 0:
        selected = selected[: int(args.limit)]

    explicit_pid = bool(args.project_id)
    rotate_tiles = int(getattr(args, "project_rotate_tiles", 0) or 0)
    rotate_every = int(getattr(args, "project_rotate_every", 0) or 0)
    project_id = args.project_id or str(state.get("flow_project_id") or plan.get("project_id") or "")
    project_name = args.project_name or str(plan.get("project_name") or "")

    worker_mock_ipc = bool(getattr(args, "worker_mock_ipc", False))
    effective_session_mode = _select_session_mode(args, gflow_bin, None, "generate_image", auto_mode="daemon")
    plan_sources = plan.get("sources") if isinstance(plan.get("sources"), dict) else {}
    cli_profile = str(getattr(args, "profile", "") or "").strip()
    plan_explicit_profile = _plan_explicit_profile(plan)
    effective_profile = resolve_effective_gflow_profile(cli_profile or plan_explicit_profile)
    if not args.dry_run and not worker_mock_ipc and not effective_profile:
        print("无法确定生图账号，请显式传入 --profile 或配置默认 profile。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    keep_char_refs = bool(getattr(args, "keep_character_local_refs", False) or plan.get("keep_character_local_refs", False))

    cli_char_reg = getattr(args, "character_registry", None)
    eff_char_reg_path = (
        str(Path(cli_char_reg).expanduser().resolve())
        if cli_char_reg
        else str(plan_sources.get("character_registry") or "").strip()
    )
    if eff_char_reg_path:
        cr_file = Path(eff_char_reg_path).expanduser()
        loaded_cr = load_json_safe(cr_file, default=None)
        if not cr_file.is_file() or not isinstance(loaded_cr, (dict, list)):
            print(f"角色注册表缺失或格式错误: {eff_char_reg_path}", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        eff_char_reg_path = str(cr_file.resolve())

    cli_media_map = getattr(args, "reuse_project_media_map", None)
    eff_media_map_path = (
        str(Path(cli_media_map).expanduser().resolve())
        if cli_media_map
        else str(plan_sources.get("reuse_project_media_map") or "").strip()
    )
    extra_media_map: dict[str, Any] | None = None
    if eff_media_map_path:
        rm_file = Path(eff_media_map_path).expanduser()
        loaded_rm = load_json_safe(rm_file, default=None)
        if not rm_file.is_file() or not isinstance(loaded_rm, dict):
            print("项目媒体映射缺失或格式错误", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        extra_media_map = loaded_rm

    cli_gflow_db = str(getattr(args, "gflow_db", "") or "").strip()
    cli_no_db_reuse = bool(getattr(args, "no_gflow_db_reuse", False))
    plan_gflow_db = str(plan_sources.get("gflow_db") or "").strip()
    plan_no_db_reuse = bool(plan_sources.get("no_gflow_db_reuse", False))
    if cli_no_db_reuse or cli_gflow_db.lower() in {"none", "off", "disable", "disabled"}:
        explicit_gflow_db = cli_gflow_db.lower() if cli_gflow_db else plan_gflow_db
        eff_no_db_reuse = True
    elif cli_gflow_db:
        explicit_gflow_db = str(Path(cli_gflow_db).expanduser().resolve())
        eff_no_db_reuse = False
    else:
        explicit_gflow_db = plan_gflow_db
        eff_no_db_reuse = plan_no_db_reuse or (explicit_gflow_db.lower() in {"none", "off", "disable", "disabled"})
    has_explicit_db_file = bool(explicit_gflow_db) and explicit_gflow_db.lower() not in {"none", "off", "disable", "disabled"}
    use_gflow_db = (not eff_no_db_reuse) and (has_explicit_db_file or not worker_mock_ipc)
    if use_gflow_db and has_explicit_db_file:
        ok_db, err_db = validate_explicit_gflow_db(explicit_gflow_db)
        if not ok_db:
            print(err_db, file=sys.stderr)
            return EXIT_VALIDATION_ERROR
    auto_run_db = resolve_profile_db_path(effective_profile) if (use_gflow_db and not has_explicit_db_file) else None
    effective_lookup_db = explicit_gflow_db if has_explicit_db_file else (str(auto_run_db) if auto_run_db else "")
    char_reg_cache: dict[str, list[dict[str, Any]]] = {}
    db_map_cache: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
    run_sha_cache: dict[Any, str] = {}

    def _prepare_job_for_project(raw_job: dict[str, Any], target_pid: str, *, emit_log: bool = True) -> dict[str, Any]:
        if target_pid not in char_reg_cache:
            char_reg_cache[target_pid] = _collect_character_registry_sources(
                args, plan.get("meta") if isinstance(plan.get("meta"), dict) else None, paths["work_dir"],
                target_project_id=target_pid, media_map=extra_media_map,
                character_registry_path=eff_char_reg_path or None,
            )
        char_reg = char_reg_cache[target_pid]
        raw_meta = raw_job.get("meta") if isinstance(raw_job.get("meta"), dict) else {}
        src_pid = str(raw_meta.get("plan_project_id") or raw_meta.get("reused_media_project_id") or plan.get("project_id") or "").strip()
        src_char_reg: list[dict[str, Any]] | None = None
        if src_pid and src_pid != target_pid:
            if src_pid not in char_reg_cache:
                char_reg_cache[src_pid] = _collect_character_registry_sources(
                    args, plan.get("meta") if isinstance(plan.get("meta"), dict) else None, paths["work_dir"],
                    target_project_id=src_pid, media_map=extra_media_map,
                    character_registry_path=eff_char_reg_path or None,
                )
            src_char_reg = char_reg_cache[src_pid]
        prepared = _job_for_project(
            raw_job,
            target_pid,
            keep_character_local_refs=keep_char_refs,
            use_gflow_db=use_gflow_db,
            character_registry=char_reg,
            source_character_registry=src_char_reg,
        )
        prepared = dedupe_character_local_refs(
            [prepared],
            character_registry=char_reg,
            target_project_id=target_pid,
            keep_character_local_refs=keep_char_refs,
            emit_log=emit_log,
            sha_cache=run_sha_cache,
        )[0]
        if target_pid and count_local_upload_refs(prepared.get("refs")) > 0:
            stale_ids = _get_project_stale_media_ids(state, target_pid)
            runtime_map = _prepare_runtime_media_map(
                state, extra_media_map, target_pid, expected_profile=effective_profile,
            )
            db_map: dict[str, Any] | None = None
            if use_gflow_db:
                cache_key = (target_pid, tuple(sorted(stale_ids)))
                if cache_key not in db_map_cache:
                    db_map_cache[cache_key] = load_gflow_db_project_media_map(
                        target_pid,
                        db_path=effective_lookup_db,
                        profile=effective_profile,
                        exclude_media_ids=stale_ids,
                    )
                db_map = db_map_cache[cache_key]
            prepared = apply_project_media_reuse(
                [prepared],
                target_pid,
                media_id_map=runtime_map,
                use_gflow_db=use_gflow_db,
                db_media_map=db_map,
                emit_log=emit_log,
                sha_cache=run_sha_cache,
                exclude_media_ids=stale_ids,
            )[0]
        prepared["subcmd"] = "i2i" if prepared.get("refs") else "t2i"
        return prepared

    gov = _get_governor(args, profile=effective_profile)
    policy = _make_policy(args)
    init_summary = gov.summarize_image(policy)
    if init_summary.get("recent_waf_recovery") and not only_ids:
        capped_selected: list[dict[str, Any]] = []
        wave_counts: dict[int, int] = {}
        for j in selected:
            wid = int(j.get("wave_id", 1))
            cnt_w = wave_counts.get(wid, 0)
            if cnt_w < 5:
                capped_selected.append(j)
                wave_counts[wid] = cnt_w + 1
        if len(capped_selected) < len(selected):
            print(
                f"[WAF 60m恢复降档] 检测到处于 WAF 恢复期（冷静期解锁后 60 分钟），单波生图上限自动收缩为 5 条"
                f"（{len(selected)} -> {len(capped_selected)}）。",
                file=sys.stderr,
            )
            selected = capped_selected

    _, transport_info = resolve_flow_runtime_env(getattr(args, "transport", "ui_automation"))
    if transport_info["requested"] == "auto":
        print(f"[Flow transport] ui_automation ({transport_info['reason']})", file=sys.stderr)
    if args.dry_run:
        summary_dry = gov.summarize_image(policy)
        preview = []
        dry_errors: list[str] = []
        for j in selected:
            pj = _prepare_job_for_project(j, project_id, emit_log=False)
            v_errs = _validate_prepared_image_job(pj, allow_missing_refs=bool(getattr(args, "allow_missing_refs", False)))
            if v_errs:
                dry_errors.extend(v_errs)
            est_up = count_local_upload_refs(pj.get("refs"))
            preview.append({
                "job_id": pj["job_id"],
                "wave_id": pj["wave_id"],
                "model": pj["model"],
                "count": pj.get("count", 4),
                "subcmd": "i2i" if pj.get("refs") else "t2i",
                "est_uploads": est_up,
                "out_file": pj["out_file"],
                "gflow_args": _build_gflow_image_args(pj, pj["model"], project_id, project_name, effective_profile),
            })
        if dry_errors:
            for derr in dry_errors:
                print(f"[Flow运行前校验失败] {derr}", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        print(json.dumps({
            "dry_run": True,
            "selected_count": len(preview),
            "session_mode": effective_session_mode,
            "transport": transport_info,
            "effective_max_recaptcha_10m": summary_dry.get("effective_max_recaptcha_per_window"),
            "project_rotate_tiles": rotate_tiles,
            "daily_heat_rest_every": policy.image_daily_heat_rest_every,
            "jobs": preview,
        }, ensure_ascii=False, indent=2))
        return EXIT_OK

    if not selected:
        print(json.dumps({"ok": True, "message": "无待执行生图任务（均已完成或跳过）"}, ensure_ascii=False))
        return EXIT_OK

    lock_path = _flow_lock_path(args, gov, profile=effective_profile)
    episode_tag = str(paths["work_dir"].name)
    completed = 0
    deferred = 0
    last_wave: int | None = None
    worker_out_dir = Path(args.work_dir).resolve() / "images"

    def _record_and_halt_failure(
        jid: str,
        action: str,
        eff_model: str,
        pool: str,
        rc: int,
        stdout_str: str,
        stderr_str: str,
        request_sent: bool | None,
        submit_start_ts: float,
        worker_failure: dict[str, Any] | None = None,
    ) -> int:
        nonlocal project_id
        failure = decode_gflow_failure(rc, stdout_str, stderr_str, worker_failure)
        if request_sent is not None:
            failure["request_sent"] = request_sent
        cat, msg, runner_rc = classify_gflow_image_failure(rc, stdout_str, stderr_str, worker_failure)
        reconcile = needs_reconciliation(failure)
        rec_tokens = 0 if is_local_pre_submit_failure(rc, failure["request_sent"]) else 1
        gov.record_event(
            action, episode_tag, jid, 0.0, cat,
            exit_code=rc, model=eff_model, quota_pool=pool,
            recaptcha_tokens=rec_tokens, submit_start_ts=submit_start_ts, is_waf=cat == "WAF_403",
            request_sent=failure["request_sent"], upload_tokens=upload_tokens,
            uploads_sent=actual_uploads_sent, upload_uncertain=actual_upload_uncertain, **telemetry,
        )
        if cat == "WAF_403":
            gov.trip_breaker(msg, requires_manual_reset=True, is_waf=True, policy=policy)
        elif cat == "AUTH_LOCK":
            gov.trip_breaker(msg, requires_manual_reset=True, is_waf=False)
        elif cat == "RATE_LIMIT":
            _trip_image_rate_limit_breaker(gov, policy, msg, stdout_str, stderr_str)
        elif cat == "MODEL_QUOTA_EXCEEDED":
            gov.trip_model_breaker(pool, msg)

        wf = worker_failure if isinstance(worker_failure, dict) else {}
        fail_pid = str(wf.get("project_id") or "").strip()
        fail_profile = str(wf.get("profile") or "").strip()
        fail_mock_compat = bool(
            worker_mock_ipc and fail_profile == "mock" and not cli_profile and not plan_explicit_profile
        )
        fail_profile_ok = (not fail_profile) or fail_mock_compat or (fail_profile == effective_profile)
        if fail_pid and not project_id and fail_profile_ok:
            project_id = fail_pid
            state["flow_project_id"] = fail_pid
            print(
                f"[Flow项目ID保留] 任务 {jid} 失败前已创建项目 {fail_pid}，已写入 flow_image_state.json['flow_project_id']，"
                "续跑将复用该项目避免重复建项目与重复传图。",
                file=sys.stderr,
            )
        fail_media_ids = [str(x).strip() for x in (wf.get("media_ids") or []) if str(x or "").strip()]
        fail_partial_images = [str(x).strip() for x in (wf.get("images") or []) if str(x or "").strip()]
        fail_undownloaded = [str(x).strip() for x in (wf.get("undownloaded_media_ids") or []) if str(x or "").strip()]

        new_st = "IN_FLIGHT_UNCERTAIN" if reconcile else {
            "CONTENT_POLICY": "CONTENT_POLICY", "MODEL_QUOTA_EXCEEDED": "QUOTA_DEFERRED",
        }.get(cat, "FAILED")
        stale_grid_ids = extract_stale_grid_media_ids(stderr_str, msg, stdout_str)
        newly_blacklisted: list[str] = []
        if stale_grid_ids and project_id:
            newly_blacklisted = _record_stale_grid_media_ids(state, project_id, stale_grid_ids)
            for ck in [k for k in list(db_map_cache.keys()) if k[0] == project_id]:
                db_map_cache.pop(ck, None)
            print(
                f"[Flow失效UUID拉黑] 项目 {project_id[:8]} 网格未检出旧资产 {stale_grid_ids}，"
                "已记入 flow_image_state.json['stale_media_uuids']，下次续跑将自动跳过并改走本地上传；"
                "若单项目已积压较多素材，建议按大波切换清爽新 Project。",
                file=sys.stderr,
            )
        page_info = _extract_page_telemetry(worker_failure, effective_session_mode)
        _record_state_page_telemetry(state, page_info, clear_missing=True)
        st_jobs[jid].update({
            "status": new_st,
            "request_sent": failure["request_sent"],
            "next_action": failure.get("next_action"),
            "operation_id": failure.get("operation_id"),
            "media_id": failure.get("media_id"),
            "upload_tokens": upload_tokens,
            "uploads_sent": actual_uploads_sent,
            "upload_uncertain": actual_upload_uncertain,
            "error": msg,
            "gflow_exit": rc,
            "stderr_tail": _format_stderr_excerpt(stderr_str),
            "updated_at": iso_now(),
            **({"media_ids": fail_media_ids} if fail_media_ids else {}),
            **({"partial_images": fail_partial_images} if fail_partial_images else {}),
            **({"undownloaded_media_ids": fail_undownloaded} if fail_undownloaded else {}),
            **({"stale_media_uuids": stale_grid_ids} if stale_grid_ids else {}),
            **page_info,
        })
        _persist_progress(paths, plan, state, gov, policy)
        append_jsonl(paths["log_path"], {
            "ts": iso_now(),
            "job_id": jid,
            "event": cat,
            "model": eff_model,
            "exit_code": rc,
            "recaptcha_tokens": rec_tokens,
            "upload_tokens": upload_tokens,
            "uploads_sent": actual_uploads_sent,
            "upload_uncertain": actual_upload_uncertain,
            "reason": msg,
            "stderr_tail": _format_stderr_excerpt(stderr_str),
            **({"project_id": fail_pid} if fail_pid else {}),
            **({"partial_images": fail_partial_images} if fail_partial_images else {}),
            **({"undownloaded_media_ids": fail_undownloaded} if fail_undownloaded else {}),
            **({"stale_media_uuids": stale_grid_ids, "stale_media_uuids_added": newly_blacklisted} if stale_grid_ids else {}),
            **page_info,
        })
        if fail_partial_images:
            print(
                f"[Flow部分落盘提示] {jid} 生成已完成且已有 {len(fail_partial_images)} 张图落盘本地，"
                "续跑前请先检查已有产物再决定是否重跑。",
                file=sys.stderr,
            )
        print(f"[Flow零重试停机] {jid} -> {cat}: {msg}", file=sys.stderr)
        return EXIT_UNCERTAIN_IN_FLIGHT if reconcile and cat != "WAF_403" else runner_rc

    with flow_state_locks(lock_path, paths["state_path"]):
        try:
            latest_plan = load_json_safe(paths["plan_path"], default=None)
        except (OSError, ValueError):
            latest_plan = None
        if not isinstance(latest_plan, dict) or not latest_plan.get("ok") or canonical_json_digest(latest_plan) != plan_digest:
            print(
                f"检测到生图计划文件 {paths['plan_path']} 在获取状态锁前已变更，为防止使用旧项目、旧参考图或旧账号配置提交，已中止执行，请重新运行。",
                file=sys.stderr,
            )
            return EXIT_VALIDATION_ERROR
        state = _load_state(paths["state_path"])
        st_jobs = state["jobs"]
        if _needs_reconcile():
            return EXIT_UNCERTAIN_IN_FLIGHT
        selected = [job for job in selected if _eligible(job)]
        if not selected:
            print(json.dumps({"ok": True, "message": "无待执行生图任务（均已完成或跳过）"}, ensure_ascii=False))
            return EXIT_OK
        project_id = args.project_id or str(state.get("flow_project_id") or plan.get("project_id") or "")
        if (blocked := gov.network_block()) is not None:
            print(blocked[1], file=sys.stderr)
            return blocked[0]
        try:
            effective_session_mode = _image_session_mode(
                args, gflow_bin, gov, "generate_image", profile=effective_profile,
            )
        except VideoWarmSessionStartupError as exc:
            print(exc, file=sys.stderr)
            return exc.exit_code
        if state.get("session_mode") and state.get("session_mode") != effective_session_mode:
            _clear_stale_page_telemetry(state, effective_session_mode)
        else:
            state["session_mode"] = effective_session_mode
            if effective_session_mode == "cold":
                _clear_stale_page_telemetry(state, effective_session_mode)
        active_worker: WarmSessionClient | VideoDaemonSessionClient | None = None
        last_daemon_identity: dict[str, Any] | None = None
        if effective_session_mode == "daemon":
            init_dm = _job_daemon_probe(args, gov, profile=effective_profile)
            if isinstance(init_dm, dict) and init_dm.get("state_file"):
                last_daemon_identity = {
                    "state_path": Path(str(init_dm["state_file"])),
                    "pid": int(init_dm.get("pid") or 0),
                    "token": str(init_dm.get("token") or ""),
                    "chrome_launch_id": str(init_dm.get("chrome_launch_id") or ""),
                }

        def _capture_daemon_identity(worker_obj: Any) -> dict[str, Any] | None:
            if worker_obj is None:
                return None
            is_dm = isinstance(worker_obj, VideoDaemonSessionClient) or bool(getattr(worker_obj, "is_daemon", False))
            st_p = getattr(worker_obj, "state_path", None)
            if not is_dm or st_p is None:
                return None
            return {
                "state_path": Path(st_p),
                "pid": int(getattr(worker_obj, "pid", 0) or 0),
                "token": str(getattr(worker_obj, "token", "") or ""),
                "chrome_launch_id": str(getattr(worker_obj, "chrome_launch_id", "") or ""),
            }

        def _estimate_image_job_fallback_uploads(cur_job: dict[str, Any], cur_pid: str) -> int:
            cur_refs = cur_job.get("refs") or []
            if not any(is_media_uuid(str(r or "").strip()) for r in cur_refs):
                return 0
            rt_records: dict[str, list[tuple[str, str]]] = {}
            jm = cur_job.get("meta") or {}
            rm_refs = jm.get("reused_media_refs") or {}
            rm_shas = jm.get("reused_media_sha256s") or {}
            if isinstance(rm_refs, dict):
                for orig_p, m_uid in rm_refs.items():
                    u_k = str(m_uid or "").strip().lower()
                    s_v = str((rm_shas or {}).get(orig_p) or "").strip().lower()
                    if u_k and orig_p and s_v:
                        rt_records.setdefault(u_k, []).append((str(orig_p), s_v))
            rt_map_est = _prepare_runtime_media_map(state, extra_media_map, cur_pid, expected_profile=effective_profile)
            for info_e in (rt_map_est.get("jobs") or {}).values():
                if not isinstance(info_e, dict):
                    continue
                if info_e.get("media_id") and info_e.get("out_file") and info_e.get("sha256"):
                    rt_records.setdefault(str(info_e["media_id"]).strip().lower(), []).append(
                        (str(info_e["out_file"]), str(info_e["sha256"]).strip().lower())
                    )
                for c_e in (info_e.get("candidates") or []):
                    if isinstance(c_e, dict) and c_e.get("media_id") and c_e.get("local_path") and c_e.get("sha256"):
                        rt_records.setdefault(str(c_e["media_id"]).strip().lower(), []).append(
                            (str(c_e["local_path"]), str(c_e["sha256"]).strip().lower())
                        )
            return count_verified_uuid_fallback_uploads(
                cur_refs,
                profile=effective_profile,
                db_path=effective_lookup_db or None,
                use_gflow_db=use_gflow_db,
                runtime_records=rt_records,
                sha_cache=run_sha_cache,
            )

        try:
            for idx, job in enumerate(selected):
                jid = job["job_id"]
                cur_wave = int(job.get("wave_id", 1))
                if last_wave is not None and cur_wave != last_wave:
                    if active_worker is not None:
                        cap_id = _capture_daemon_identity(active_worker)
                        if cap_id is not None:
                            last_daemon_identity = cap_id
                        active_worker.close()
                        active_worker = None
                        _clear_stale_page_telemetry(state, effective_session_mode)
                    if not args.no_sleep:
                        wave_summary = gov.summarize_image(policy)
                        r_lo = float(args.wave_rest_min)
                        r_hi = float(args.wave_rest_max)
                        if wave_summary.get("recent_waf_recovery"):
                            r_lo = max(r_lo, 480.0)
                            r_hi = max(r_hi, 600.0)
                        rest = random.uniform(min(r_lo, r_hi), max(r_lo, r_hi))
                        if effective_session_mode == "daemon":
                            note = f"保持共享热 daemon 并休眠 {rest:.1f}s（空闲超 600s 下次使用前将自动重建页签）"
                        else:
                            note = f"休眠 {rest:.1f}s"
                        print(f"[Flow波间冷却] 切换至 Wave {cur_wave}，{note}", file=sys.stderr)
                        time.sleep(rest)

                req_cnt = max(1, min(4, int(job.get("count") or 4)))
                cur_count = int(state.get("flow_project_count") or 0)
                cur_tiles = int(state.get("flow_project_tiles") if state.get("flow_project_tiles") is not None else cur_count)
                need_rotate_tiles = (rotate_tiles > 0 and cur_tiles > 0 and (cur_tiles + req_cnt) > rotate_tiles)
                need_rotate_count = (rotate_every > 0 and cur_count >= rotate_every)
                if (not explicit_pid) and project_id and (need_rotate_tiles or need_rotate_count):
                    hist = state.setdefault("flow_project_history", [])
                    hist.append({
                        "project_id": project_id,
                        "count": cur_count,
                        "tiles": cur_tiles,
                        "rotated_at": iso_now(),
                    })
                    why = f"累计 {cur_tiles} tiles (阈值 {rotate_tiles})" if need_rotate_tiles else f"已满 {rotate_every} 次提交"
                    print(f"[Flow Project 卫生轮换] 旧 Project {project_id} {why}，自动切新 Project ...", file=sys.stderr)
                    project_id = ""
                    state["flow_project_id"] = ""
                    state["flow_project_count"] = 0
                    state["flow_project_tiles"] = 0
                    base_pname = (args.project_name or str(plan.get("project_name") or episode_tag)).strip()
                    project_name = f"{base_pname}_p{len(hist) + 1}"

                job = _prepare_job_for_project(job, project_id, emit_log=True)
                prep_errors = _validate_prepared_image_job(
                    job, allow_missing_refs=bool(getattr(args, "allow_missing_refs", False)),
                )
                if prep_errors:
                    err_summary = " | ".join(prep_errors)
                    st_jobs[jid] = {
                        **(st_jobs.get(jid) or {}),
                        "status": "FAILED",
                        "error": err_summary,
                        "updated_at": iso_now(),
                    }
                    _persist_progress(paths, plan, state, gov, policy)
                    append_jsonl(paths["log_path"], {
                        "ts": iso_now(),
                        "job_id": jid,
                        "event": "RUNTIME_VALIDATION_FAILED",
                        "errors": prep_errors,
                    })
                    print(f"[Flow提交前复验失败] {err_summary}", file=sys.stderr)
                    return EXIT_VALIDATION_ERROR
                eff_model = str(job["model"])
                est_uploads = count_local_upload_refs(job.get("refs"))
                est_fallback_uploads = _estimate_image_job_fallback_uploads(job, project_id)
                est_max_uploads = est_uploads + est_fallback_uploads
                has_uploads = est_uploads > 0
                action = "image_i2i" if job.get("refs") else "image_t2i"
                creating_new_project = (not bool(project_id)) and (action != "image_upscale")
                allowed, wait_sec, reason, exit_code, summary = gov.check_image_pre_submit(
                    action, eff_model, policy, count=req_cnt, has_uploads=has_uploads,
                    est_uploads=est_uploads, fallback_uploads=est_fallback_uploads,
                    episode=episode_tag, wave_id=cur_wave,
                    creating_new_project=creating_new_project,
                )
                if not allowed and exit_code == EXIT_MODEL_QUOTA and eff_model in ("nano3", "nano-pro") and _can_downgrade_to_nano2(job):
                    eff_model = "nano2"
                    allowed, wait_sec, reason, exit_code, summary = gov.check_image_pre_submit(
                        action, eff_model, policy, count=req_cnt, has_uploads=has_uploads,
                        est_uploads=est_uploads, fallback_uploads=est_fallback_uploads,
                        episode=episode_tag, wave_id=cur_wave,
                        creating_new_project=creating_new_project,
                    )

                if allowed and summary.get("heat_rest_due") and not args.no_sleep:
                    stop_res: dict[str, Any] | None = None
                    if active_worker is not None:
                        cap_id = _capture_daemon_identity(active_worker)
                        if cap_id is not None:
                            last_daemon_identity = cap_id
                        raw_close = active_worker.close(force_stop=True)
                        stop_res = raw_close if isinstance(raw_close, dict) else {"ok": False, "stopped": False, "error": "worker.close(force_stop=True) 未返回有效关停回执"}
                        active_worker = None
                    elif effective_session_mode == "daemon":
                        if last_daemon_identity is not None:
                            stop_res = stop_video_daemon(
                                last_daemon_identity["state_path"],
                                expected_pid=int(last_daemon_identity.get("pid") or 0),
                                expected_token=str(last_daemon_identity.get("token") or ""),
                                expected_launch_id=str(last_daemon_identity.get("chrome_launch_id") or ""),
                            )
                        else:
                            stop_res = stop_video_daemon(
                                _resolve_daemon_state_path(effective_profile, getattr(args, "daemon_state_file", ""), governor=gov)
                            )
                    if stop_res is not None and (not stop_res.get("ok") or not stop_res.get("stopped")):
                        stop_err = str(stop_res.get("error") or stop_res.get("rpc_error") or "热会话强停未确认")
                        _clear_stale_page_telemetry(state, effective_session_mode)
                        _persist_progress(paths, plan, state, gov, policy)
                        append_jsonl(paths["log_path"], {
                            "ts": iso_now(),
                            "job_id": jid,
                            "event": "HEAT_REST_STOP_FAILED",
                            "session_mode": effective_session_mode,
                            "stop_receipt": stop_res,
                            "reason": stop_err,
                        })
                        print(
                            f"[Flow日内热度大休阻断] 无法确认热会话已安全关停，拒绝记录大休并原地停机保留诊断：{stop_err}",
                            file=sys.stderr,
                        )
                        return EXIT_HARD_BLOCK
                    if stop_res is not None and stop_res.get("ok") and stop_res.get("stopped"):
                        last_daemon_identity = None
                    _clear_stale_page_telemetry(state, effective_session_mode)
                    heat_rest = random.uniform(
                        float(policy.image_daily_heat_rest_min_sec),
                        float(policy.image_daily_heat_rest_max_sec),
                    )
                    hr_reasons = " / ".join(summary.get("image_heat_rest_reasons") or []) or f"累计提交={summary.get('daily_image_submits')}"
                    print(
                        f"[Flow日内热度大休] 命中周期大休（{hr_reasons}），"
                        f"已验证强关热会话并休眠 {heat_rest:.1f}s ...",
                        file=sys.stderr,
                    )
                    time.sleep(heat_rest)
                    gov.record_heat_rest()
                    allowed, wait_sec, reason, exit_code, summary = gov.check_image_pre_submit(
                        action, eff_model, policy, count=req_cnt, has_uploads=has_uploads,
                        est_uploads=est_uploads, fallback_uploads=est_fallback_uploads,
                        episode=episode_tag, wave_id=cur_wave,
                        creating_new_project=creating_new_project,
                    )

                if not allowed:
                    if exit_code == EXIT_MODEL_QUOTA:
                        st_jobs[jid] = {**(st_jobs.get(jid) or {}), "status": "QUOTA_DEFERRED", "model": eff_model, "error": reason, "updated_at": iso_now()}
                        deferred += 1
                        _persist_progress(paths, plan, state, gov, policy)
                        append_jsonl(paths["log_path"], {"ts": iso_now(), "job_id": jid, "event": "QUOTA_DEFERRED", "model": eff_model, "reason": reason})
                        continue
                    print(f"[Flow门禁停机] {reason}", file=sys.stderr)
                    _persist_progress(paths, plan, state, gov, policy)
                    return exit_code

                sleep_sec = _calc_gap_sleep(summary, wait_sec, is_first_in_run=(idx == 0), has_uploads=has_uploads)
                if sleep_sec > 0.2 and not args.no_sleep:
                    if summary.get("new_project_heat_rest_due") and sleep_sec >= max(
                        float(summary.get("pack_switch_wait_sec") or 0.0),
                        float(summary.get("s2s_wait_sec") or 0.0),
                        float(summary.get("finish_floor_wait_sec") or 0.0),
                        float(summary.get("probe_wait_sec") or 0.0),
                    ):
                        heat_reasons = " / ".join(summary.get("new_project_heat_reasons") or [])
                        print(
                            f"[Flow新项目前热度大休] 即将新建 Project 且近期热度偏高（{heat_reasons}），"
                            f"{jid} 保留热会话静置排空 {sleep_sec:.1f}s（12–18m，低热自动跳过）...",
                            file=sys.stderr,
                        )
                        time.sleep(sleep_sec)
                        gov.record_heat_rest()
                    elif summary.get("pack_switch_detected") and (
                        float(summary.get("pack_switch_wait_sec") or 0.0) > 0.2
                        or sleep_sec > max(
                            float(summary.get("s2s_wait_sec") or 0.0),
                            float(summary.get("finish_floor_wait_sec") or 0.0),
                            float(summary.get("probe_wait_sec") or 0.0),
                        ) + 30.0
                    ):
                        sw_kind = "跨波" if summary.get("pack_switch_kind") == "wave" else "跨包"
                        sw_mode = "WAF 恢复期 8–10m" if summary.get("recent_waf_recovery") else "日常 4–6m"
                        sw_from = str(summary.get("pack_switch_from_episode") or "")
                        print(
                            f"[Flow{sw_kind}波间冷却] 从 {sw_from} 切换至 {episode_tag}（Wave {cur_wave} · {sw_mode}），"
                            f"{jid} 建项/上传提交前等待 {sleep_sec:.1f}s ...",
                            file=sys.stderr,
                        )
                        time.sleep(sleep_sec)
                    else:
                        print(f"[Flow防WAF冷却] {jid} 提交前等待 {sleep_sec:.1f}s ...", file=sys.stderr)
                        time.sleep(sleep_sec)

                if effective_session_mode != "cold" and active_worker is None:
                    try:
                        active_worker = _start_image_session(
                            args, effective_session_mode, gflow_bin, gov, policy, "generate_image", worker_out_dir,
                            profile=effective_profile,
                        )
                    except VideoWarmSessionStartupError as exc:
                        _clear_stale_page_telemetry(state, effective_session_mode)
                        _persist_progress(paths, plan, state, gov, policy)
                        append_jsonl(paths["log_path"], {
                            "ts": iso_now(),
                            "job_id": jid,
                            "event": "SESSION_START_FAILED",
                            "session_mode": effective_session_mode,
                            "page_telemetry_missing": True,
                            "exit_code": exc.exit_code,
                            "reason": str(exc),
                        })
                        print(exc, file=sys.stderr)
                        return exc.exit_code
                    # 每次新建或附着新会话实例时清空旧页签快照，避免首个回执缺失时沿用上一实例数据
                    _clear_stale_page_telemetry(state, effective_session_mode)
                    cap_start_id = _capture_daemon_identity(active_worker)
                    if cap_start_id is not None:
                        last_daemon_identity = cap_start_id
                telemetry = _session_telemetry(active_worker, effective_session_mode)
                upload_tokens = est_max_uploads
                actual_uploads_sent: bool | None = None if est_max_uploads else False
                actual_upload_uncertain = est_max_uploads > 0
                job_meta_rt = job.get("meta") or {}
                runtime_transform_fields: dict[str, Any] = {
                    "effective_refs": list(job.get("refs") or []),
                    "effective_subcmd": "i2i" if job.get("refs") else "t2i",
                    "effective_reference_entities": list(job.get("reference_entities") or []),
                    "keep_character_local_refs": keep_char_refs,
                    "use_gflow_db": use_gflow_db,
                }
                if job_meta_rt.get("deduped_character_refs"):
                    runtime_transform_fields["deduped_character_refs"] = list(job_meta_rt["deduped_character_refs"])
                if job_meta_rt.get("reused_media_refs"):
                    runtime_transform_fields["reused_media_refs"] = dict(job_meta_rt["reused_media_refs"])
                    runtime_transform_fields["reused_media_match_by"] = dict(job_meta_rt.get("reused_media_match_by") or {})
                    runtime_transform_fields["reused_media_sources"] = dict(job_meta_rt.get("reused_media_sources") or {})
                st_jobs[jid] = {
                    **(st_jobs.get(jid) or {}),
                    "status": "IN_FLIGHT_UNCERTAIN",
                    "model": eff_model,
                    "profile": effective_profile,
                    "started_at": iso_now(),
                    "error": "",
                    **runtime_transform_fields,
                }
                _persist_progress(paths, plan, state, gov, policy)

                pool = image_quota_pool(action, eff_model)
                raw_imgs: list[dict[str, Any]] = []
                ret_pid = ""
                ret_profile = ""
                worker_input_media_ids: list[str] = []
                page_info = _extract_page_telemetry(None, effective_session_mode)

                used_worker = active_worker is not None
                if active_worker is not None:
                    gen_payload = {
                        "job_id": jid,
                        "mode": "i2i" if job.get("refs") else "t2i",
                        "prompt": str(job["prompt"]),
                        "model": eff_model,
                        "aspect": str(job["aspect"]),
                        "thinking_level": job.get("thinking_level", ""),
                        "count": req_cnt,
                        "refs": list(job.get("refs") or []),
                        "reference_entities": list(job.get("reference_entities") or []),
                        "reference_entity_names": list(job.get("reference_entity_names") or []),
                        "project_id": project_id,
                        "project_name": project_name,
                        "output_file": str(Path(job["out_file"]).resolve()),
                        "out_dir": str(Path(job["out_file"]).resolve().parent),
                        "ui_mode": "classic",
                        "profile": effective_profile,
                        "timeout_s": int(args.timeout),
                        "page_max_mints": args.page_max_mints,
                        "page_max_age_sec": args.page_max_age_sec,
                        "recent_waf_recovery": bool(summary.get("recent_waf_recovery")),
                    }
                    if worker_mock_ipc:
                        gen_payload.update({
                            key: job[key]
                            for key in ("mock_error", "mock_behavior", "mock_input_media_ids")
                            if key in job
                        })
                else:
                    g_args = _build_gflow_image_args(job, eff_model, project_id, project_name, effective_profile)
                submit_start_ts = time.time()
                img_dispatch_lock_path = resolve_global_dispatch_lock_path(_flow_lock_path(args, gov, profile=effective_profile))
                try:
                    with GlobalDispatchLock(
                        img_dispatch_lock_path,
                        profile=effective_profile,
                        action=action,
                        job_id=jid,
                    ):
                        submit_start_ts = time.time()
                        if active_worker is not None:
                            w_res = active_worker.generate(gen_payload, timeout=int(args.timeout))
                        else:
                            res = _run_gflow(gflow_bin, g_args, timeout=int(args.timeout))
                except subprocess.TimeoutExpired:
                    timeout_page = _extract_page_telemetry(None, effective_session_mode)
                    _record_state_page_telemetry(state, timeout_page, clear_missing=True)
                    upload_estimate = {
                        "upload_tokens": upload_tokens,
                        "uploads_sent": actual_uploads_sent,
                        "upload_uncertain": actual_upload_uncertain,
                    }
                    gov.record_event(
                        action, episode_tag, jid, 0.0, "TIMEOUT",
                        exit_code=124, model=eff_model, quota_pool=pool,
                        recaptcha_tokens=1, submit_start_ts=submit_start_ts,
                        wave_id=cur_wave, **upload_estimate, **telemetry,
                    )
                    process = "flow_session_worker" if used_worker else "gflow"
                    st_jobs[jid].update({
                        "status": "IN_FLIGHT_UNCERTAIN", "next_action": "reconcile",
                        "error": f"{process} 执行超时，保留在途标记，禁止自动重试",
                        "updated_at": iso_now(), **upload_estimate, **timeout_page,
                    })
                    _persist_progress(paths, plan, state, gov, policy)
                    append_jsonl(paths["log_path"], {
                        "ts": iso_now(), "job_id": jid, "event": "TIMEOUT", "model": eff_model,
                        **upload_estimate, **timeout_page,
                    })
                    return EXIT_UNCERTAIN_IN_FLIGHT

                if active_worker is not None:
                    if any(w_res.get(key) is not None for key in (
                        "upload_tokens", "uploaded_refs_count", "uploads_sent", "upload_uncertain",
                    )):
                        upload_tokens = int(
                            w_res["upload_tokens"]
                            if w_res.get("upload_tokens") is not None
                            else (w_res.get("uploaded_refs_count") or 0)
                        )
                        actual_uploads_sent = (
                            bool(w_res["uploads_sent"]) if w_res.get("uploads_sent") is not None
                            else (False if upload_tokens == 0 else None)
                        )
                        actual_upload_uncertain = (
                            bool(w_res["upload_uncertain"]) if w_res.get("upload_uncertain") is not None
                            else upload_tokens > 0
                        )
                    elif not w_res.get("ok") and is_local_pre_submit_failure(
                        int(w_res.get("exit_code") or 1), w_res.get("request_sent"),
                    ):
                        upload_tokens = 0
                        actual_uploads_sent = actual_upload_uncertain = False
                    page_info = _extract_page_telemetry(w_res, effective_session_mode)
                    _record_state_page_telemetry(state, page_info, clear_missing=True)
                    if w_res.get("session_dead"):
                        cap_dead_id = _capture_daemon_identity(active_worker)
                        if cap_dead_id is not None:
                            last_daemon_identity = cap_dead_id
                        dead_close = active_worker.close(force_stop=True)
                        if isinstance(dead_close, dict) and dead_close.get("ok") and dead_close.get("stopped"):
                            last_daemon_identity = None
                        active_worker = None
                    if not w_res.get("ok"):
                        return _record_and_halt_failure(
                            jid, action, eff_model, pool,
                            int(w_res.get("exit_code") or 1),
                            "",
                            str(w_res.get("stderr") or ""),
                            w_res.get("request_sent"),
                            submit_start_ts, w_res,
                        )
                    ret_pid = str(w_res.get("project_id") or "").strip()
                    ret_profile = str(w_res.get("profile") or "").strip()
                    worker_input_media_ids = [
                        str(x).strip() for x in (w_res.get("input_media_ids") or []) if str(x or "").strip()
                    ]
                    w_imgs = w_res.get("images") or []
                    w_mids = w_res.get("media_ids") or []
                    raw_imgs = [
                        {
                            "index": i + 1,
                            "media_id": str(w_mids[i]) if i < len(w_mids) else "",
                            "local_path": str(lp),
                            "seed": None,
                        }
                        for i, lp in enumerate(w_imgs)
                    ]
                else:
                    if res.returncode != 0:
                        if is_local_pre_submit_failure(res.returncode, None):
                            upload_tokens = 0
                            actual_uploads_sent = actual_upload_uncertain = False
                        return _record_and_halt_failure(
                            jid, action, eff_model, pool,
                            res.returncode, res.stdout, res.stderr, None, submit_start_ts,
                        )
                    payload = business_json(res.stdout)
                    if isinstance(payload, dict):
                        worker_input_media_ids = [
                            str(x).strip() for x in (payload.get("input_media_ids") or []) if str(x or "").strip()
                        ]
                        ret_profile = str(payload.get("profile") or "").strip()
                    raw_imgs, ret_pid = _extract_images_meta(payload)

                if used_worker:
                    mock_compat = bool(
                        worker_mock_ipc and ret_profile == "mock" and not cli_profile and not plan_explicit_profile
                    )
                    if not mock_compat and (not effective_profile or not ret_profile or ret_profile != effective_profile):
                        return _record_and_halt_failure(
                            jid, action, eff_model, pool, 1, "",
                            f"worker 回传 profile={ret_profile!r} 缺失或与请求有效 profile={effective_profile!r} 不一致，拒绝归档待对账",
                            True, submit_start_ts, {"next_action": "reconcile"},
                        )
                elif ret_profile and ret_profile != effective_profile:
                    return _record_and_halt_failure(
                        jid, action, eff_model, pool, 1, "",
                        f"CLI 回传 profile={ret_profile!r} 与请求有效 profile={effective_profile!r} 不一致，拒绝归档待对账",
                        True, submit_start_ts, {"next_action": "reconcile"},
                    )
                bound_profile = (ret_profile if ret_profile and ret_profile != "mock" else "") or effective_profile
                if worker_input_media_ids:
                    runtime_transform_fields["effective_input_media_ids"] = list(worker_input_media_ids)

                if not raw_imgs or not any(item.get("media_id") for item in raw_imgs):
                    return _record_and_halt_failure(
                        jid, action, eff_model, pool, 1, "", "图片成功载荷缺少生成媒体",
                        True, submit_start_ts, {"next_action": "reconcile"},
                    )

                if project_id and (not ret_pid or ret_pid != project_id):
                    return _record_and_halt_failure(
                        jid, action, eff_model, pool, 1, "",
                        f"worker 回传 project_id={ret_pid!r} 缺失或与请求 project_id={project_id!r} 不一致，拒绝归档待对账",
                        True, submit_start_ts, {"next_action": "reconcile"},
                    )
                if ret_pid and not project_id:
                    project_id = ret_pid
                    state["flow_project_id"] = ret_pid

                out_png = Path(job["out_file"]).resolve()
                out_png.parent.mkdir(parents=True, exist_ok=True)
                candidates: list[dict[str, Any]] = []
                for idx_im, item in enumerate(raw_imgs, start=1):
                    lp = Path(item["local_path"]).resolve() if item.get("local_path") else None
                    if lp is None or not lp.is_file():
                        for ext_c in (out_png.suffix, ".png", ".jpg", ".jpeg", ".webp"):
                            cand_p = out_png.with_name(f"{out_png.stem}_{idx_im}{ext_c}") if len(raw_imgs) > 1 else out_png.with_suffix(ext_c)
                            if cand_p.is_file():
                                lp = cand_p
                                break
                    if lp and lp.is_file():
                        candidates.append({
                            "index": idx_im,
                            "media_id": item.get("media_id") or "",
                            "local_path": str(lp),
                            "seed": item.get("seed"),
                            "sha256": sha256_file(lp),
                        })
                if not candidates and out_png.is_file():
                    candidates.append({
                        "index": 1,
                        "media_id": next(item["media_id"] for item in raw_imgs if item.get("media_id")),
                        "local_path": str(out_png),
                        "seed": None,
                        "sha256": sha256_file(out_png),
                    })

                if not candidates:
                    return _record_and_halt_failure(
                        jid, action, eff_model, pool, 1, "", "图片生成成功但产物缺失",
                        True, submit_start_ts, {"next_action": "reconcile"},
                    )
                cand_pool = candidates
                good_candidates: list[dict[str, Any]] = []
                bad_candidates: list[dict[str, Any]] = []
                good_sim_info: dict[str, Any] = {"checked_refs": 0, "max_similarity": 0.0}
                bad_sim_info: dict[str, Any] = {"checked_refs": 0, "max_similarity": 0.0}
                # 按本次实际生效的 refs 构建 Same Image 门禁比对集合：
                # 1) 纯 UUID 任务也主动反查运行态 DONE 产物与只读 gflow.db；
                # 2) 仅当本地副本实测 SHA-256 仍与登记哈希完全一致时才做视觉比对，防止被覆盖的旧文件误拦/漏拦。
                reused_map_rt = (job.get("meta") or {}).get("reused_media_refs") or {}
                reused_shas_rt = (job.get("meta") or {}).get("reused_media_sha256s") or {}
                effective_refs_list = [str(r or "").strip() for r in (job.get("refs") or []) if str(r or "").strip()]
                seen_eff_refs = {r.lower() if is_media_uuid(r) else r for r in effective_refs_list}
                for w_mid_in in worker_input_media_ids:
                    k_mid_in = w_mid_in.lower() if is_media_uuid(w_mid_in) else w_mid_in
                    if k_mid_in and k_mid_in not in seen_eff_refs:
                        seen_eff_refs.add(k_mid_in)
                        effective_refs_list.append(w_mid_in)
                has_uuid_refs = any(is_media_uuid(r) for r in effective_refs_list)

                uid_records: dict[str, list[tuple[str, str]]] = {}

                def _add_uid_record(uid_val: str, path_val: str, sha_val: str) -> None:
                    u = str(uid_val or "").strip().lower()
                    if not u:
                        return
                    s_clean = str(sha_val or "").strip().lower()
                    if not SHA256_HEX_RE.fullmatch(s_clean):
                        s_clean = ""
                    p_clean = str(path_val or "").strip()
                    pair = (p_clean, s_clean)
                    bucket = uid_records.setdefault(u, [])
                    if pair not in bucket:
                        bucket.append(pair)

                for orig_p, r_uid in reused_map_rt.items():
                    _add_uid_record(str(r_uid), str(orig_p), str(reused_shas_rt.get(orig_p) or ""))

                if has_uuid_refs and project_id:
                    rt_lookup = _prepare_runtime_media_map(
                        state, extra_media_map, project_id, expected_profile=bound_profile,
                    )
                    for rt_job in (rt_lookup.get("jobs") or {}).values():
                        if not isinstance(rt_job, dict):
                            continue
                        _add_uid_record(
                            str(rt_job.get("media_id") or ""),
                            str(rt_job.get("out_file") or ""),
                            str(rt_job.get("sha256") or ""),
                        )
                        for rt_c in (rt_job.get("candidates") or []):
                            if isinstance(rt_c, dict):
                                _add_uid_record(
                                    str(rt_c.get("media_id") or ""),
                                    str(rt_c.get("local_path") or ""),
                                    str(rt_c.get("sha256") or ""),
                                )
                    if use_gflow_db:
                        same_img_cache_key = (project_id, ())
                        if same_img_cache_key not in db_map_cache:
                            db_map_cache[same_img_cache_key] = load_gflow_db_project_media_map(
                                project_id, db_path=explicit_gflow_db, profile=bound_profile,
                            )
                        for ent in (db_map_cache.get(same_img_cache_key) or {}).get("entries") or []:
                            if isinstance(ent, dict):
                                _add_uid_record(
                                    str(ent.get("media_id") or ""),
                                    str(ent.get("path") or ""),
                                    str(ent.get("sha256") or ""),
                                )

                same_img_refs: list[str] = []
                same_img_mids: set[str] = set()
                same_img_shas: set[str] = set()
                same_img_extra_unverifiable: list[str] = []
                for cur_s in effective_refs_list:
                    if is_media_uuid(cur_s):
                        u_low = cur_s.lower()
                        same_img_mids.add(u_low)
                        matched_verified_local = False
                        saw_stale_copy = False
                        for rec_path, rec_sha in uid_records.get(u_low) or []:
                            if rec_sha:
                                same_img_shas.add(rec_sha)
                            if rec_path and Path(rec_path).is_file():
                                if rec_sha:
                                    cur_disk_sha = cached_sha256_file(rec_path, run_sha_cache)
                                    if cur_disk_sha and cur_disk_sha == rec_sha:
                                        same_img_refs.append(rec_path)
                                        matched_verified_local = True
                                        break
                                    saw_stale_copy = True
                                else:
                                    saw_stale_copy = True
                        if not matched_verified_local:
                            if saw_stale_copy:
                                same_img_extra_unverifiable.append(f"stale_local_copy_sha256_mismatch:{u_low}")
                            same_img_refs.append(cur_s)
                    else:
                        same_img_refs.append(cur_s)

                for cand in cand_pool:
                    c_ok, c_sim = check_same_image_bug(
                        Path(cand["local_path"]),
                        same_img_refs,
                        min_bytes=32 if worker_mock_ipc else 1024,
                        out_media_id=str(cand.get("media_id") or ""),
                        ref_media_ids=same_img_mids,
                        ref_sha256s=same_img_shas,
                        extra_unverifiable=same_img_extra_unverifiable,
                    )
                    if c_ok:
                        good_candidates.append(cand)
                        if c_sim.get("max_similarity", 0.0) >= good_sim_info.get("max_similarity", 0.0):
                            good_sim_info = c_sim
                    else:
                        bad_entry = dict(cand)
                        bad_entry["same_image"] = c_sim
                        bad_candidates.append(bad_entry)
                        if c_sim.get("max_similarity", 0.0) >= bad_sim_info.get("max_similarity", 0.0):
                            bad_sim_info = c_sim

                if len(cand_pool) <= 1:
                    same_image_halt = len(bad_candidates) > 0
                else:
                    same_image_halt = len(bad_candidates) >= max(2, len(cand_pool) - 1)

                actual_units = max(1, len(candidates) or req_cnt)
                if same_image_halt:
                    primary_bad = Path(cand_pool[0]["local_path"])
                    if primary_bad.is_file():
                        _materialize_image_file(primary_bad, out_png)
                    media_id = cand_pool[0].get("media_id") or ""
                    gov.record_event(
                        action, episode_tag, jid, 0.0,
                        "SAME_IMAGE_SUSPECT",
                        exit_code=0, model=eff_model, quota_pool=pool,
                        recaptcha_tokens=1, quota_units=actual_units,
                        submit_start_ts=submit_start_ts, upload_tokens=upload_tokens,
                        uploads_sent=actual_uploads_sent, upload_uncertain=actual_upload_uncertain,
                        wave_id=cur_wave, **telemetry,
                    )
                    reason_si = str(bad_sim_info.get("reason") or "Stage 2A 门禁拦截")
                    st_jobs[jid].update({
                        "status": "SAME_IMAGE_SUSPECT",
                        "profile": bound_profile,
                        "out_file": str(out_png),
                        "media_id": media_id,
                        "candidates": candidates,
                        "upload_tokens": upload_tokens,
                        "uploads_sent": actual_uploads_sent,
                        "upload_uncertain": actual_upload_uncertain,
                        "same_image": bad_sim_info,
                        "same_image_filtered": bad_candidates,
                        "error": reason_si,
                        "updated_at": iso_now(),
                        **runtime_transform_fields,
                        **page_info,
                    })
                    _persist_progress(paths, plan, state, gov, policy)
                    append_jsonl(paths["log_path"], {
                        "ts": iso_now(),
                        "job_id": jid,
                        "event": "SAME_IMAGE_SUSPECT",
                        "detail": bad_sim_info,
                        "bad_count": len(bad_candidates),
                        "upload_tokens": upload_tokens,
                        "uploads_sent": actual_uploads_sent,
                        "upload_uncertain": actual_upload_uncertain,
                        **runtime_transform_fields,
                        **page_info,
                    })
                    print(f"[Stage 2A 拦截] {jid}: {reason_si}", file=sys.stderr)
                    return EXIT_SAME_IMAGE

                # 过滤掉少数 Same Image 坏图后，以首张好图落盘主图
                primary_cand = good_candidates[0]
                primary_src = Path(primary_cand["local_path"])
                if primary_src.is_file():
                    _materialize_image_file(primary_src, out_png)
                media_id = primary_cand.get("media_id") or ""
                selected_index = int(primary_cand.get("index") or 1)
                sim_info = good_sim_info

                # 新版 flow.google.com 实锤：1 次提交（无论 1x/2x/4x）仅耗 1 次生成提交令牌，模型日额按实际张数扣减
                gov.record_event(
                    action, episode_tag, jid, 0.0,
                    "OK",
                    exit_code=0, model=eff_model, quota_pool=pool,
                    recaptcha_tokens=1, quota_units=actual_units,
                    submit_start_ts=submit_start_ts, upload_tokens=upload_tokens,
                    uploads_sent=actual_uploads_sent, upload_uncertain=actual_upload_uncertain,
                    wave_id=cur_wave, **telemetry,
                )

                pick_grid_path = ""
                if len(good_candidates) > 1:
                    pg = paths["pick_dir"] / f"{jid}_pick_{len(good_candidates)}x.png"
                    if build_pick_grid_sheet([Path(c["local_path"]) for c in good_candidates], pg, label=jid,
                                             indices=[c["index"] for c in good_candidates]):
                        pick_grid_path = str(pg)

                multiple = req_cnt > 1 or len(candidates) > 1
                defer_policy = getattr(args, "defer_commit_4x", None)
                defer_commit = multiple and (defer_policy if defer_policy is not None else job.get("adapter") == "video-recreation-p2")
                ok_commit, commit_msg = (True, "等待质检选图") if defer_commit else commit_adapter_output(job, out_png)
                if not ok_commit:
                    st_jobs[jid].update({"status": "ADAPTER_ERROR", "out_file": str(out_png), "media_id": media_id, "error": commit_msg, "updated_at": iso_now()})
                    _persist_progress(paths, plan, state, gov, policy)
                    return 1

                state["flow_project_count"] = int(state.get("flow_project_count") or 0) + 1
                state["flow_project_tiles"] = int(
                    state.get("flow_project_tiles") if state.get("flow_project_tiles") is not None else 0
                ) + actual_units
                job_update: dict[str, Any] = {
                    "status": "DONE",
                    "model": eff_model,
                    "profile": bound_profile,
                    "count": len(good_candidates),
                    "selected_index": selected_index,
                    "candidates": good_candidates,
                    "pick_grid": pick_grid_path,
                    "out_file": str(out_png),
                    "sha256": sha256_file(out_png),
                    "media_id": media_id,
                    "project_id": project_id,
                    "upload_tokens": upload_tokens,
                    "uploads_sent": actual_uploads_sent,
                    "upload_uncertain": actual_upload_uncertain,
                    "same_image": sim_info,
                    "commit_note": commit_msg,
                    "commit_status": "DEFERRED_FOR_QC" if defer_commit else "COMMITTED",
                    "qc_status": "",
                    "requested_count": req_cnt,
                    "qc_commit_key": "",
                    "error": "",
                    "updated_at": iso_now(),
                    **runtime_transform_fields,
                    **page_info,
                }
                if bad_candidates:
                    job_update["same_image_filtered"] = bad_candidates
                st_jobs[jid].update(job_update)
                _persist_progress(paths, plan, state, gov, policy)
                append_jsonl(paths["log_path"], {
                    "ts": iso_now(),
                    "job_id": jid,
                    "event": "DONE",
                    "model": eff_model,
                    "count": len(good_candidates),
                    "actual_units": actual_units,
                    "filtered_bad": len(bad_candidates),
                    "upload_tokens": upload_tokens,
                    "uploads_sent": actual_uploads_sent,
                    "upload_uncertain": actual_upload_uncertain,
                    "media_id": media_id,
                    "pick_grid": pick_grid_path,
                    "out_file": str(out_png),
                    **runtime_transform_fields,
                    **page_info,
                })
                completed += 1
                last_wave = cur_wave
        finally:
            if active_worker is not None:
                active_worker.close()
                active_worker = None

    print(json.dumps({
        "ok": deferred == 0,
        "completed": completed,
        "quota_deferred": deferred,
        "transport": transport_info,
        "session_mode": effective_session_mode,
        "flow_project_id": project_id,
        "flow_project_tiles": int(state.get("flow_project_tiles") or 0),
        "progress_md": str(paths["progress_md"]),
    }, ensure_ascii=False, indent=2))
    return EXIT_MODEL_QUOTA if (completed == 0 and deferred > 0) else EXIT_OK



def _apply_qc_pick(job: dict[str, Any], info: dict[str, Any], pick: Any) -> None:
    candidates = info.get("candidates") or []
    count = max(len(candidates), int(info.get("requested_count") or job.get("count") or info.get("count") or 1))
    selected = next((c for c in candidates if str(c["index"]) == str(pick)), None)
    if info.get("status") != "DONE" or (selected is None and (pick is not None or count > 1)):
        info.update(qc_status="MANUAL_REVIEW", qc_reason="请核对任务状态并提供有效的候选编号")
        return
    from PIL import Image

    main = Path(info["out_file"])
    src = Path(selected["local_path"]) if selected else main
    try:
        # Validate the source before replacing the preview or invoking save-unit.
        with Image.open(src) as image:
            image.load()
            png = image.format == "PNG"
            if not png or src.resolve() != main.resolve():
                with tempfile.NamedTemporaryFile(dir=main.parent, suffix=".png", delete=False) as handle:
                    staging = Path(handle.name)
                try:
                    if png:
                        shutil.copyfile(src, staging)
                    else:
                        image.save(staging, format="PNG")
                    image.close()
                    staging.replace(main)
                finally:
                    staging.unlink(missing_ok=True)
        digest = sha256_file(main)
        index = selected["index"] if selected else info.get("selected_index", 1)
        key = f"{index}/{digest}"
        if selected:
            info.update(selected_index=index, media_id=selected.get("media_id") or "")
        info["sha256"] = digest
        if info.get("qc_commit_key") == key and info.get("commit_status") == "COMMITTED":
            return
        ok, message = commit_adapter_output(job, main)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        ok, message = False, str(exc)
    if ok:
        info.update(commit_status="COMMITTED", commit_note=message, qc_commit_key=key)
    else:
        info.update(qc_status="COMMIT_FAILED", commit_status="FAILED", qc_reason=message)


def cmd_qc_prep(args: argparse.Namespace) -> int:
    paths = _work_paths(Path(args.work_dir))
    plan = load_json_safe(paths["plan_path"], default=None)
    if not isinstance(plan, dict):
        print("未找到 flow_image_plan.json", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    if args.apply_qc_result:
        plan_digest = canonical_json_digest(plan)
        profile = resolve_effective_gflow_profile(getattr(args, "profile", "") or _plan_explicit_profile(plan))
        gov = _get_governor(args, profile=profile)
        with flow_state_locks(_flow_lock_path(args, gov, profile=profile), paths["state_path"]):
            try:
                latest_plan = load_json_safe(paths["plan_path"], default=None)
            except (OSError, ValueError):
                latest_plan = None
            if not isinstance(latest_plan, dict) or canonical_json_digest(latest_plan) != plan_digest:
                print(f"检测到生图计划文件 {paths['plan_path']} 在获取状态锁前已变更，请重新运行 qc-prep。", file=sys.stderr)
                return EXIT_VALIDATION_ERROR
            return _prepare_image_qc(args, paths, latest_plan, governor=gov)
    return _prepare_image_qc(args, paths, plan)


def _prepare_image_qc(args, paths, plan, *, governor=None) -> int:
    state = _load_state(paths["state_path"])
    st_jobs: dict[str, Any] = state["jobs"]
    job_map = {j["job_id"]: j for j in (plan.get("jobs") or [])}

    if args.apply_qc_result:
        qc_raw = load_json_safe(Path(args.apply_qc_result), default=None)
        if not isinstance(qc_raw, dict):
            print("非法 qc_result.json", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        entries = qc_raw.get("items") if isinstance(qc_raw.get("items"), dict) else qc_raw
        remedy_list: list[dict[str, Any]] = []
        updated = 0
        for jid, rec in entries.items():
            if jid not in st_jobs or not isinstance(rec, dict):
                continue
            qst = str(rec.get("qc_status") or "").upper()
            if qst not in ("PASS", "REMEDY", "FAIL", "MANUAL_REVIEW") or jid not in job_map:
                continue
            info = st_jobs[jid]
            info.update(qc_status=qst, qc_reason=str(rec.get("reason") or ""),
                        defect_notes=rec.get("defect_notes") or [],
                        candidate_notes=rec["candidate_notes"] if isinstance(rec.get("candidate_notes"), dict) else {})
            if qst == "PASS":
                _apply_qc_pick(job_map[jid], info, rec.get("pick_index"))
            updated += 1
            if qst == "REMEDY" and int(st_jobs[jid].get("remedy_count") or 0) < 1 and jid in job_map:
                base_j = dict(job_map[jid])
                new_prompt = str(rec.get("remedy_prompt") or "").strip() or base_j["prompt"]
                remedy_list.append({
                    "job_id": f"{jid}_remedy1",
                    "prompt": new_prompt,
                    "model": base_j["model"],
                    "aspect": base_j["aspect"],
                    "count": 1,
                    "refs": base_j.get("refs") or [],
                    "out_file": base_j["out_file"],
                    "fallback_policy": base_j.get("fallback_policy") or "strict",
                })
                st_jobs[jid]["remedy_count"] = int(st_jobs[jid].get("remedy_count") or 0) + 1
        _persist_progress(paths, plan, state, governor, _make_policy(args))
        rem_path = ""
        if remedy_list:
            rp = paths["qc_dir"] / "remedy_jobs.json"
            atomic_write_json(rp, {"project_id": state.get("flow_project_id") or plan.get("project_id") or "", "jobs": remedy_list})
            rem_path = str(rp)
        review = write_manual_review_report([{"job_id": jid, **info} for jid, info in st_jobs.items()], paths["qc_dir"])
        ok = not review["commit_failed_count"]
        print(json.dumps({"ok": ok, "updated": updated, "remedy_count": len(remedy_list), "remedy_jobs": rem_path,
                          **review}, ensure_ascii=False, indent=2))
        return EXIT_OK if ok else 1

    only_ids = {x.strip() for x in (args.jobs or "").split(",") if x.strip()}
    items: list[dict[str, Any]] = []
    for j in (plan.get("jobs") or []):
        jid = j["job_id"]
        if only_ids and jid not in only_ids:
            continue
        info = st_jobs.get(jid) or {}
        if info.get("status") != "DONE":
            continue
        items.append({
            "job_id": jid,
            "model": info.get("model") or j.get("model"),
            "out_file": info.get("out_file") or j.get("out_file"),
            "media_id": info.get("media_id") or "",
            "prompt": j.get("prompt") or "",
            "pick_grid": info.get("pick_grid", ""),
            "count": info.get("count", 1),
            "candidates": info.get("candidates", []),
            "max_similarity": (info.get("same_image") or {}).get("max_similarity", 0.0),
        })
    res = build_qc_contact_sheets(items, paths["qc_dir"], per_page=args.per_page)
    print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_upscale(args: argparse.Namespace) -> int:
    gflow_bin = find_gflow_bin(args.gflow_bin)
    if _explicit_cold_block(args, gflow_bin):
        return EXIT_HARD_BLOCK

    paths = _work_paths(Path(args.work_dir))
    plan = load_json_safe(paths["plan_path"], default=None)
    if not isinstance(plan, dict):
        print("未找到 flow_image_plan.json", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    plan_digest = canonical_json_digest(plan)
    state = _load_state(paths["state_path"])
    only_ids = {x.strip() for x in (args.jobs or "").split(",") if x.strip()}
    forced_scale = (args.scale or "").strip().lower()
    if forced_scale and forced_scale not in ("2k", "4k"):
        print("非法 --scale（仅支持 2k 或 4k）", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    def _select_targets(st_jobs, job_ids):
        targets: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        for j in (plan.get("jobs") or []):
            jid = j["job_id"]
            if job_ids and jid not in job_ids:
                continue
            info = st_jobs.get(jid) or {}
            if info.get("status") != "DONE" or not info.get("media_id"):
                continue
            if info.get("commit_status") == "DEFERRED_FOR_QC":
                continue
            if (not args.skip_qc_check) and info.get("qc_status") and info.get("qc_status") != "PASS":
                continue
            scale = forced_scale or str(j.get("upscale_scale") or "").lower()
            if scale not in ("2k", "4k"):
                continue
            if (not args.force) and info.get("upscaled_scale") == scale and info.get("upscaled_file") and Path(info["upscaled_file"]).is_file():
                continue
            targets.append((j, info, scale))
        return targets

    def _needs_reconcile(targets):
        uncertain = [job["job_id"] for job, info, _ in targets if info.get("upscale_status") == "IN_FLIGHT_UNCERTAIN"]
        if uncertain and not getattr(args, "retry_uncertain", False):
            print(f"图片超分结果待核对，停止重选：{uncertain}", file=sys.stderr)
            return True
        return False

    targets = _select_targets(state["jobs"], only_ids)
    if _needs_reconcile(targets):
        return EXIT_UNCERTAIN_IN_FLIGHT
    if args.limit and args.limit > 0:
        targets = targets[: int(args.limit)]

    req_batch_size = int(getattr(args, "batch_size", 0) or 0)
    has_4k = (forced_scale == "4k") or any(sc == "4k" for _, _, sc in targets)
    up_batch_size = req_batch_size if req_batch_size > 0 else (3 if has_4k else 5)
    if has_4k and req_batch_size > 3:
        print(
            f"[高危告警] 4K 图片超分单波安全上限为 3 张，当前 --batch-size {req_batch_size} 极易触发 Flow HTTP 500！",
            file=sys.stderr,
        )
    remaining_targets = [j["job_id"] for j, _, _ in targets[up_batch_size:]]
    if up_batch_size > 0 and len(targets) > up_batch_size:
        targets = targets[:up_batch_size]

    if args.dry_run:
        prev = [{"job_id": j["job_id"], "media_id": info["media_id"], "scale": sc} for j, info, sc in targets]
        print(json.dumps({
            "dry_run": True,
            "selected_count": len(prev),
            "batch_size": up_batch_size,
            "remaining_targets": remaining_targets,
            "targets": prev,
        }, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not targets:
        print(json.dumps({"ok": True, "message": "无待放大图片（请确认已完成 1K 出图、含 media_id 且指定 --scale 4k/2k）"}, ensure_ascii=False))
        return EXIT_OK

    cli_profile = str(getattr(args, "profile", "") or "").strip()
    target_profiles = {str(info.get("profile") or "").strip() for _, info, _ in targets} - {""}
    if len(target_profiles) > 1 or (cli_profile and target_profiles and cli_profile not in target_profiles):
        print("所选图片的归档账号有冲突，请用 --jobs 选择同一账号的图片，并核对 --profile。", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    effective_profile_up = resolve_effective_gflow_profile(
        cli_profile or next(iter(target_profiles), "") or _plan_explicit_profile(plan)
    )
    gov, policy = _get_governor(args, profile=effective_profile_up), _make_policy(args)
    lock_path = _flow_lock_path(args, gov, profile=effective_profile_up)
    episode_tag = str(paths["work_dir"].name)
    done_cnt = 0

    with flow_state_locks(lock_path, paths["state_path"]), contextlib.ExitStack() as sessions:
        try:
            latest_plan = load_json_safe(paths["plan_path"], default=None)
        except (OSError, ValueError):
            latest_plan = None
        if not isinstance(latest_plan, dict) or canonical_json_digest(latest_plan) != plan_digest:
            print(f"检测到生图计划文件 {paths['plan_path']} 在获取状态锁前已变更，请重新运行 upscale。", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        state = _load_state(paths["state_path"])
        targets = _select_targets(state["jobs"], {job["job_id"] for job, _, _ in targets})
        if _needs_reconcile(targets):
            return EXIT_UNCERTAIN_IN_FLIGHT
        if not targets:
            return EXIT_OK
        if any(info.get("profile") and str(info["profile"]).strip() != effective_profile_up for _, info, _ in targets):
            print("所选图片的归档账号已变化，请重新核对 --profile。", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        if (blocked := gov.network_block()) is not None:
            print(blocked[1], file=sys.stderr)
            return blocked[0]
        try:
            mode = _image_session_mode(args, gflow_bin, gov, "upscale_image", profile=effective_profile_up)
        except VideoWarmSessionStartupError as exc:
            print(exc, file=sys.stderr)
            return exc.exit_code
        worker = None
        for idx, (job, info, scale) in enumerate(targets):
            jid = job["job_id"]
            allowed, wait_sec, reason, exit_code, summary = gov.check_image_pre_submit("image_upscale", "upscale", policy, scale=scale)
            if not allowed:
                print(f"[Flow放大门禁停机] {reason}", file=sys.stderr)
                return exit_code
            sleep_sec = _calc_gap_sleep(summary, wait_sec, is_first_in_run=(idx == 0))
            if idx == 0 and getattr(args, "browser_engine", "auto") == "auto":
                last_ts_val = float(summary.get("last_ts") or 0.0)
                if last_ts_val > 0.0 and (time.time() - last_ts_val) < 25.0:
                    sleep_sec = max(sleep_sec, random.uniform(15.0, 25.0))
            if idx > 0:
                scale_gap = random.uniform(60.0, 90.0) if scale == "4k" else random.uniform(50.0, 75.0)
                sleep_sec = max(sleep_sec, scale_gap)
            if sleep_sec > 0.2 and not args.no_sleep:
                print(f"[Flow放大防WAF冷却] {jid} ({scale}) 等待 {sleep_sec:.1f}s ...", file=sys.stderr)
                time.sleep(sleep_sec)

            pid = args.project_id or str(info.get("project_id") or state.get("flow_project_id") or plan.get("project_id") or "")
            pool = image_quota_pool("image_upscale", "upscale", scale=scale)
            target_mid = str(info["media_id"])
            orig_1k = Path(info["out_file"]).resolve()
            selected_candidate = None
            if getattr(args, "pick", 0):
                matched = next((c for c in (info.get("candidates") or []) if int(c.get("index", 0)) == int(args.pick)), None)
                if matched and matched.get("media_id"):
                    target_mid = str(matched["media_id"])
                    if matched.get("local_path") and Path(matched["local_path"]).is_file():
                        orig_1k = Path(matched["local_path"]).resolve()
                        selected_candidate = orig_1k
            with tempfile.TemporaryDirectory(prefix="gflow_up_") as td:
                cmd = ["image", "upscale", target_mid, "--scale", scale, "--out", td, "--transport", "ui_automation", "--json"]
                if pid:
                    cmd.extend(["--project", pid])
                if effective_profile_up:
                    cmd.extend(["--profile", effective_profile_up])
                if mode != "cold" and worker is None:
                    try:
                        worker = _start_image_session(
                            args, mode, gflow_bin, gov, policy, "upscale_image", paths["work_dir"],
                            profile=effective_profile_up,
                        )
                    except VideoWarmSessionStartupError as exc:
                        _clear_stale_page_telemetry(state, mode)
                        _persist_progress(paths, plan, state, gov, policy)
                        append_jsonl(paths["log_path"], {
                            "ts": iso_now(), "job_id": jid, "event": "UPSCALE_SESSION_START_FAILED",
                            "session_mode": mode, "page_telemetry_missing": True,
                            "exit_code": exc.exit_code, "reason": str(exc),
                        })
                        print(exc, file=sys.stderr)
                        return exc.exit_code
                    sessions.callback(worker.close)
                    _clear_stale_page_telemetry(state, mode)
                telemetry = _session_telemetry(worker, mode)
                submit_start_ts = time.time()
                info.update(upscale_status="IN_FLIGHT_UNCERTAIN", upscale_media_id=target_mid, upscale_scale_requested=scale)
                _persist_progress(paths, plan, state, gov, policy)
                ipc_failure: dict[str, Any] = {}
                stdout = stderr = ""
                up_page_info = _extract_page_telemetry(None, mode)
                up_img_dispatch_lock_path = resolve_global_dispatch_lock_path(_flow_lock_path(args, gov, profile=effective_profile_up))
                try:
                    with GlobalDispatchLock(
                        up_img_dispatch_lock_path,
                        profile=effective_profile_up,
                        action="image_upscale",
                        job_id=jid,
                    ):
                        submit_start_ts = time.time()
                        if worker is not None:
                            ipc_failure = worker.upscale_image({
                                "job_id": jid, "media_id": target_mid, "project_id": pid, "scale": scale,
                                "out_dir": td, "profile": effective_profile_up, "timeout_s": args.timeout,
                                "recent_waf_recovery": bool(summary.get("recent_waf_recovery")),
                                "page_max_mints": args.page_max_mints, "page_max_age_sec": args.page_max_age_sec,
                            }, timeout=args.timeout)
                            up_page_info = _extract_page_telemetry(ipc_failure, mode)
                            _record_state_page_telemetry(state, up_page_info, clear_missing=True)
                            rc = int(ipc_failure.get("exit_code") or (0 if ipc_failure.get("ok") else 1))
                            stderr = str(ipc_failure.get("stderr") or "")
                            if ipc_failure.get("session_dead"):
                                worker.close(force_stop=True)
                        else:
                            result = _run_gflow(gflow_bin, cmd, timeout=int(args.timeout))
                            rc, stdout, stderr = result.returncode, result.stdout, result.stderr
                            _record_state_page_telemetry(state, up_page_info, clear_missing=True)
                except subprocess.TimeoutExpired:
                    rc, stderr = 124, "Flow 图片超分超时，结果待对账"
                    up_page_info = _extract_page_telemetry(None, mode)
                    _record_state_page_telemetry(state, up_page_info, clear_missing=True)
                if rc == 0:
                    try:
                        suffixes = (".png", ".jpg", ".jpeg", ".webp")
                        if worker is not None:
                            if (pid and ipc_failure.get("project_id") != pid
                                    or ipc_failure.get("media_id") != target_mid or ipc_failure.get("scale") != scale):
                                raise ValueError("图片超分响应与请求不一致")
                            upscaled = validate_upscale_local_file(str(ipc_failure.get("out_path") or ""), td, suffixes)
                        else:
                            upscaled = verified_upscale_path(stdout, td, target_mid, scale, suffixes, project_id=pid)
                    except (ValueError, OSError) as exc:
                        rc, stderr = 1, str(exc)
                        ipc_failure = {"request_sent": True, "next_action": "reconcile"}
                if rc:
                    failure = decode_gflow_failure(rc, stdout, stderr, ipc_failure)
                    cat, msg, runner_rc = classify_gflow_image_failure(rc, stdout, stderr, ipc_failure)
                    reconcile = needs_reconciliation(failure)
                    sent = failure["request_sent"]
                    rec_tokens = 0 if is_local_pre_submit_failure(rc, sent) else 1
                    gov.record_event(
                        "image_upscale", episode_tag, jid, 0.0, cat, exit_code=rc,
                        model=scale, quota_pool=pool, recaptcha_tokens=rec_tokens,
                        submit_start_ts=submit_start_ts, is_waf=cat == "WAF_403", request_sent=sent, **telemetry,
                    )
                    if cat in ("WAF_403", "AUTH_LOCK"):
                        gov.trip_breaker(msg, requires_manual_reset=True, is_waf=cat == "WAF_403", policy=policy)
                    elif cat == "RATE_LIMIT":
                        _trip_image_rate_limit_breaker(gov, policy, msg, stdout, stderr)
                    elif cat == "MODEL_QUOTA_EXCEEDED":
                        gov.trip_model_breaker(pool, msg)
                    stderr_excerpt = _format_stderr_excerpt(stderr)
                    info.update(
                        upscale_status="IN_FLIGHT_UNCERTAIN" if reconcile else "FAILED",
                        upscale_error=msg, upscale_gflow_exit=rc, upscale_request_sent=sent,
                        upscale_stderr_tail=stderr_excerpt, updated_at=iso_now(), **up_page_info,
                    )
                    _persist_progress(paths, plan, state, gov, policy)
                    append_jsonl(paths["log_path"], {
                        "ts": iso_now(), "job_id": jid, "event": f"UPSCALE_{cat}", "scale": scale,
                        "gflow_exit": rc, "reason": msg, "stderr_tail": stderr_excerpt, **up_page_info,
                    })
                    print(f"[Flow放大零重试停机] {jid}: {msg}\n{stderr_excerpt}", file=sys.stderr)
                    return EXIT_UNCERTAIN_IN_FLIGHT if reconcile and cat != "WAF_403" else runner_rc

                orig_1k = Path(info["out_file"]).resolve()
                if selected_candidate is not None:
                    _materialize_image_file(selected_candidate, orig_1k)
                    info.update(selected_index=int(args.pick), media_id=target_mid)
                backup_1k = orig_1k.with_name(f"{orig_1k.stem}.1k{orig_1k.suffix}")
                if orig_1k.is_file() and not backup_1k.is_file():
                    shutil.copy2(orig_1k, backup_1k)
                ext = upscaled.suffix.lower() or ".png"
                up_out = orig_1k.with_name(f"{orig_1k.stem}.{scale}{ext}")
                shutil.copy2(upscaled, up_out)
                if args.replace_in_place and ext == orig_1k.suffix.lower():
                    shutil.copy2(upscaled, orig_1k)

                cmp_png = paths["compare_dir"] / f"{jid}_1k_vs_{scale}.png"
                cmp_ok = build_upscale_compare_sheet(backup_1k if backup_1k.is_file() else orig_1k, up_out, cmp_png, label=jid)
                gov.record_event(
                    "image_upscale",
                    episode_tag,
                    jid,
                    0.0,
                    "OK",
                    exit_code=0,
                    model=scale,
                    quota_pool=pool,
                    recaptcha_tokens=1,
                    submit_start_ts=submit_start_ts, request_sent=True, **telemetry,
                )
                info.update({
                    "upscale_status": "DONE",
                    "upscale_request_sent": True,
                    "upscaled_scale": scale,
                    "upscaled_file": str(up_out),
                    "backup_1k": str(backup_1k) if backup_1k.is_file() else str(orig_1k),
                    "upscale_compare": str(cmp_png) if cmp_ok else "",
                    "upscale_error": "",
                    "updated_at": iso_now(),
                    **up_page_info,
                })
                _persist_progress(paths, plan, state, gov, policy)
                append_jsonl(paths["log_path"], {
                    "ts": iso_now(), "job_id": jid, "event": "UPSCALE_DONE", "scale": scale,
                    "upscaled_file": str(up_out), "compare": str(cmp_png) if cmp_ok else "", **up_page_info,
                })
                done_cnt += 1

    print(json.dumps({"ok": True, "upscaled": done_cnt, "compare_dir": str(paths["compare_dir"]), "progress_md": str(paths["progress_md"])}, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    paths = _work_paths(Path(args.work_dir))
    plan = load_json_safe(paths["plan_path"], default={}) or {}
    state = _load_state(paths["state_path"])
    profile = resolve_effective_gflow_profile(getattr(args, "profile", "") or _plan_explicit_profile(plan))
    gov, policy = _get_governor(args, profile=profile), _make_policy(args)
    summary = gov.summarize_image(policy)
    gflow_bin = find_gflow_bin(args.gflow_bin)
    eff_session_mode, _, _ = _describe_image_session_mode(args, gflow_bin, gov, profile=profile)
    counts: dict[str, int] = {}
    for j in (plan.get("jobs") or []):
        st = str((state["jobs"].get(j["job_id"]) or {}).get("status") or "PENDING")
        counts[st] = counts.get(st, 0) + 1
    proj_count = int(state.get("flow_project_count") or 0)
    proj_tiles = int(state.get("flow_project_tiles") if state.get("flow_project_tiles") is not None else proj_count)
    print(json.dumps({
        "work_dir": str(paths["work_dir"]),
        "plan_exists": paths["plan_path"].is_file(),
        "total_jobs": len(plan.get("jobs") or []),
        "counts": counts,
        "session_mode": str(state.get("session_mode") or eff_session_mode),
        "page_mints": int(state["page_mints"]) if state.get("page_mints") is not None else None,
        "page_rotations": int(state["page_rotations"]) if state.get("page_rotations") is not None else None,
        "page_age_sec": float(state["page_age_sec"]) if state.get("page_age_sec") is not None else None,
        "page_idle_sec": float(state["page_idle_sec"]) if state.get("page_idle_sec") is not None else None,
        "page_telemetry_missing": bool(state.get("page_telemetry_missing", state.get("page_mints") is None)),
        "flow_project_id": state.get("flow_project_id") or plan.get("project_id") or "",
        "flow_project_count": proj_count,
        "flow_project_tiles": proj_tiles,
        "flow_project_history_count": len(state.get("flow_project_history") or []),
        "effective_max_recaptcha_10m": summary.get("effective_max_recaptcha_per_window"),
        "daily_image_submits": summary.get("daily_image_submits", 0),
        "daily_heat_rest_every": policy.image_daily_heat_rest_every,
        "image_traffic": summary,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_reset_breaker(args: argparse.Namespace) -> int:
    profile = resolve_effective_gflow_profile(getattr(args, "profile", ""))
    gov, policy = _get_governor(args, profile=profile), _make_policy(args)
    try:
        with SingleFlightLock(_flow_lock_path(args, gov, profile=profile)):
            gov.reset_breaker(pool=args.pool or "", force=bool(getattr(args, "force", False)))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_AUTH_OR_CAPTCHA
    print(json.dumps({"ok": True, "ledger": str(gov.ledger_path), "reset_pool": args.pool or "ALL", "image_traffic": gov.summarize_image(policy)}, ensure_ascii=False, indent=2))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Google Flow (Ultra 5x · 0 积分 · 默认 4x) 自动化生图与 4K 放大调度器")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        _add_shared_policy_args(sp)
        sp.add_argument("--daemon-state-file", default="")
        sp.add_argument("--daemon-idle-timeout", type=float, default=DAEMON_IDLE_TIMEOUT)
        sp.add_argument("--ledger-path", default="", help="覆盖全局双域账本路径（测试用）")
        sp.add_argument("--profile", default="", help="gflow profile 名称（默认取 config.toml）")
        sp.add_argument("--gflow-bin", default="", help="显式指定 gflow 可执行路径")
        sp.add_argument("--gflow-python", default="", help="显式指定 gflow 所属 uv/venv Python 路径（warm 会话用）")
        sp.add_argument(
            "--session-mode",
            choices=["auto", "daemon", "warm", "cold"],
            default="auto",
            help="auto/daemon 使用跨模态共享会话，warm 可使用单波热会话，cold 仅供本地测试桩",
        )
        sp.add_argument("--min-gap-sec", type=float, default=35.0, help="向后兼容字段（默认 35.0 不覆盖 V2 随机节拍；仅显式 >35.0 时作更严底线）")
        sp.add_argument("--s2s-gap-sec", type=float, default=60.0, help="Start-to-Start 基准间隔秒数（默认 60.0，恢复期自动拉宽至 80-110s）")
        sp.add_argument("--finish-floor-sec", type=float, default=15.0, help="Finish-to-Start 喘息底线秒数（默认 15.0，日常 15-22s，恢复期 20-30s）")
        sp.add_argument("--i2i-extra-gap-min", type=float, default=15.0, help="i2i 含参考图上传额外随机缓冲下限秒数（默认 15.0）")
        sp.add_argument("--i2i-extra-gap-max", type=float, default=25.0, help="i2i 含参考图上传额外随机缓冲上限秒数（默认 25.0）")
        sp.add_argument("--max-per-hour", type=int, default=DEFAULT_IMAGE_MAX_PER_HOUR, help="滚动 1 小时生图提交上限（默认 24，WAF 60m 恢复期自动降为 15，传 0 关闭）")
        sp.add_argument("--rate-cooldown-sec", type=float, default=2100.0, help="生图限流 429 冷却秒数（默认 2100s=35m）")
        sp.add_argument("--daily-heat-rest-every", type=int, default=0, help="日内累计提交每满 N 次触发 20-30m 大休并强关 daemon（默认 0 关闭，可显式传正数开启）")
        sp.add_argument("--page-max-mints", type=int, default=DAEMON_PAGE_MAX_MINTS, help="热会话单页面最多连续提交次数后轮换页面（ui_automation 每次自动重载 DOM，默认 24 随机 20-24 作兜底，配合 1800s 空闲重装与标准标签页回收）")
        sp.add_argument("--page-max-age-sec", type=float, default=DAEMON_PAGE_MAX_AGE, help="热会话单页面最长存活秒数后轮换页面（默认 3300.0=55m 低于实测 90m 老化线，配合 600s 空闲 re-arm）")
        sp.add_argument("--gflow-db", default="", help="显式指定只读 gflow.db 路径用于同项目 SHA-256 站内 UUID 复用（传 none 禁用）")
        sp.add_argument("--no-gflow-db-reuse", action="store_true", help="禁用只读 gflow.db 自动复用同项目站内 UUID")
        sp.add_argument("--keep-character-local-refs", action="store_true", help="显式保留已立档角色的本地肖像 --ref（默认自动去重防二次 UPLOAD_IMAGE）")
        sp.add_argument("--character-registry", type=Path, default=None, help="可选：角色档案表 JSON（如 flow_project_index.json）用于按实体路径/SHA-256/角色名自动去重本地肖像")
        sp.add_argument("--max-recaptcha-10m", type=int, default=8, help="视频+生图+放大合并 10 分钟生成提交令牌上限（默认 8，硬顶 10）")
        sp.add_argument(
            "--char-cooldown-sec",
            type=float,
            default=900.0,
            help="角色建卡后默认静置冷却秒数（默认 900s=15分钟；WAF 60m 恢复期自动翻倍为 1800s=30分钟；设为 0 可关闭）",
        )
        sp.add_argument(
            "--browser-engine",
            choices=["auto", "playwright"],
            default="auto",
            help="浏览器引擎（auto 沿用 .env/环境变量，传 playwright 强制覆盖）",
        )
        sp.add_argument("--block-peak", action="store_true", help="高峰期(22:00-01:00 CST)硬拦截（适合无人值守定时跑）")

    sp_doc = sub.add_parser("doctor", help="环境、账号认证、0积分与全局单飞锁体检")
    add_common(sp_doc)
    doctor_mode = sp_doc.add_mutually_exclusive_group()
    doctor_mode.add_argument("--offline", action="store_true", help="只读本地体检（默认）")
    doctor_mode.add_argument("--online", action="store_true", help="过账本门禁后用有头 Chrome 检查认证与积分")

    sp_plan = sub.add_parser("plan", help="加载适配器清单、静态校验并分波落盘")
    add_common(sp_plan)
    sp_plan.add_argument("--work-dir", required=True)
    sp_plan.add_argument("--adapter", choices=["generic", "video-recreation-p2", "anime-prompts"], default="generic")
    sp_plan.add_argument("--jobs-file", default="", help="generic 或 video-recreation-p2 的 jobs.json")
    sp_plan.add_argument("--source-dir", default="", help="anime-prompts 的系列/单集目录")
    sp_plan.add_argument("--out-dir", default="")
    sp_plan.add_argument("--model", default="nano3")
    sp_plan.add_argument("--aspect", default="16:9")
    sp_plan.add_argument("--count", type=int, choices=[1, 2, 3, 4], default=4, help="单次出图张数（Ultra 新版 flow.google.com 默认 4x = 1 token 出 4 张供 4 选 1）")
    sp_plan.add_argument("--normal-count", type=int, choices=[0, 1, 2, 3, 4], default=0, help="分级出图：仅对未显式指定 count 的 normal 镜头覆写张数（1/2省日额，0 不覆写）")
    sp_plan.add_argument("--thinking-level", choices=["low", "medium", "high"])
    sp_plan.add_argument("--project-root", type=Path)
    sp_plan.add_argument("--reuse-project-media-map", type=Path)
    sp_plan.add_argument("--group-by-refs", action=argparse.BooleanOptionalAction, default=True, help="分波前按参考图指纹稳定分组排序，吃满同 Project 上传去重")
    sp_plan.add_argument("--fallback-policy", choices=["auto", "strict", "downgrade_to_nano2"], default="auto", help="nano3 / nano-pro 满池策略：auto（默认，hero 守主池挂起等次日 / normal 自动切 nano2）、strict、downgrade_to_nano2")
    sp_plan.add_argument("--batch-size", type=int, default=6)
    sp_plan.add_argument("--project-id", default="")
    sp_plan.add_argument("--project-name", default="")
    sp_plan.add_argument("--allow-missing-refs", action="store_true")

    sp_run = sub.add_parser("run", help="执行串行生图（默认 4x，单飞锁 + 防WAF冷却 + Stage 2A 门禁 + 零重试）")
    add_common(sp_run)
    sp_run.add_argument("--work-dir", required=True)
    sp_run.add_argument("--transport", choices=["ui_automation", "auto"], default="ui_automation",
                        help="传输策略；本地浏览器后端在 auto 时返回选择原因")
    sp_run.add_argument("--thinking-level", choices=["low", "medium", "high"])
    sp_run.add_argument("--defer-commit-4x", action=argparse.BooleanOptionalAction, default=None)
    sp_run.add_argument("--wave", type=int, default=None)
    sp_run.add_argument("--max-waves", type=int, default=1)
    sp_run.add_argument("--jobs", default="", help="逗号分隔的 job_id 过滤")
    sp_run.add_argument("--limit", type=int, default=0)
    sp_run.add_argument("--project-id", default="")
    sp_run.add_argument("--project-name", default="")
    sp_run.add_argument("--reuse-project-media-map", type=Path, default=None, help="运行期补充同项目媒体映射 JSON（如前波 flow_image_state.json，支持路径与 SHA-256 复用站内 UUID）")
    sp_run.add_argument("--project-rotate-tiles", type=int, default=0, help="单 Project 累计生成 N 张候选图(Tiles)后自动切换新 Project（默认 0 关闭，可显式传如 100 开启）")
    sp_run.add_argument("--project-rotate-every", type=int, default=0, help="向后兼容按提交次数轮换开关（默认 0 关闭，改由 --project-rotate-tiles 控制）")
    sp_run.add_argument("--lock-path", default="")
    sp_run.add_argument("--timeout", type=int, default=420)
    sp_run.add_argument("--wave-rest-min", type=float, default=240.0)
    sp_run.add_argument("--wave-rest-max", type=float, default=360.0)
    sp_run.add_argument("--worker-mock-ipc", action="store_true", help=argparse.SUPPRESS)
    sp_run.add_argument("--retry-uncertain", action="store_true")
    sp_run.add_argument("--force", action="store_true")
    sp_run.add_argument("--dry-run", action="store_true")
    sp_run.add_argument("--no-sleep", action="store_true")

    sp_qc = sub.add_parser("qc-prep", help="拼装每页 <=6 张 1K 质检接触表或写回 Neon High 质检结果")
    add_common(sp_qc)
    sp_qc.add_argument("--work-dir", required=True)
    sp_qc.add_argument("--jobs", default="")
    sp_qc.add_argument("--per-page", type=int, default=6)
    sp_qc.add_argument("--apply-qc-result", default="")

    sp_up = sub.add_parser("upscale", help="对定稿 1K 成图按需执行 2K/4K 0 积分放大并生成 1K vs 4K 对比图")
    add_common(sp_up)
    sp_up.add_argument("--work-dir", required=True)
    sp_up.add_argument("--scale", default="", help="强制放大倍率 2k 或 4k")
    sp_up.add_argument("--batch-size", type=int, default=0, help="单波放大张数上限（默认 0 按清晰度自动取 2k=5 / 4k=3；4k 超过 3 极易触发 HTTP 500）")
    sp_up.add_argument("--pick", type=int, default=0, help="4x 模式下指定放大第几张候选图 (1-4)")
    sp_up.add_argument("--jobs", default="")
    sp_up.add_argument("--limit", type=int, default=0)
    sp_up.add_argument("--project-id", default="")
    sp_up.add_argument("--lock-path", default="")
    sp_up.add_argument("--timeout", type=int, default=420)
    sp_up.add_argument("--worker-mock-ipc", action="store_true", help=argparse.SUPPRESS)
    sp_up.add_argument("--replace-in-place", action="store_true")
    sp_up.add_argument("--skip-qc-check", action="store_true")
    sp_up.add_argument("--force", action="store_true")
    sp_up.add_argument("--retry-uncertain", action="store_true", help="人工完成对账后允许重试未确认的超分")
    sp_up.add_argument("--dry-run", action="store_true")
    sp_up.add_argument("--no-sleep", action="store_true")

    sp_st = sub.add_parser("status", help="查看当前计划与今日双域配额池进度")
    add_common(sp_st)
    sp_st.add_argument("--work-dir", required=True)

    sp_rb = sub.add_parser("reset-breaker", help="人工解除全局熔断器或指定模型池隔离")
    add_common(sp_rb)
    sp_rb.add_argument("--force", action="store_true", help="人工显式强制复位静默期")
    sp_rb.add_argument("--pool", default="", help="仅重置单个池（如 nano3_1k / nano_pro / nano2_shared），留空重置全部")
    _add_daemon_subcommands(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "browser_engine", "auto") == "playwright":
        os.environ["GFLOW_CLI_BROWSER_ENGINE"] = str(args.browser_engine)
    if hasattr(args, "func"):
        return int(args.func(args))
    dispatch = {
        "doctor": cmd_doctor,
        "plan": cmd_plan,
        "run": cmd_run,
        "qc-prep": cmd_qc_prep,
        "upscale": cmd_upscale,
        "status": cmd_status,
        "reset-breaker": cmd_reset_breaker,
    }
    return int(dispatch[args.cmd](args))


if __name__ == "__main__":
    raise SystemExit(main())
