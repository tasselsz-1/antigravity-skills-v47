"""Async HTTP & whitelisted local-script step executors (no arbitrary shell)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import FORBIDDEN_CLI_FLAGS, SupervisorConfig, ensure_safe_path, redact_secrets
from .gpt_runner import run_gpt_request, run_gpt_vision_batch
from .storage import SupervisorStore

StepBuilder = Callable[[dict[str, Any], SupervisorConfig], tuple[list[str], Path]]


def _req_str(params: dict[str, Any], key: str) -> str:
    val = str(params.get(key) or "").strip()
    if not val:
        raise ValueError(f"缺少必填参数: {key}")
    return val


def _opt_str(params: dict[str, Any], key: str) -> str:
    return str(params.get(key) or "").strip()


def _ext_bridge_script(config: SupervisorConfig) -> str:
    return str((config.workspace_root / "tools" / "ext_collab" / "ext_bridge.py").resolve())


def _append_episode_flags(cmd: list[str], params: dict[str, Any], config: SupervisorConfig) -> None:
    ep_dir = _opt_str(params, "episode_dir")
    proj_dir = _opt_str(params, "project_dir")
    episode = _opt_str(params, "episode")
    out_dir = _opt_str(params, "out_dir")
    if ep_dir:
        cmd.extend(["--episode-dir", str(ensure_safe_path(ep_dir, config, must_exist=True))])
    if proj_dir:
        cmd.extend(["--project-dir", str(ensure_safe_path(proj_dir, config, must_exist=True))])
    if episode:
        cmd.extend(["--episode", episode])
    if out_dir:
        cmd.extend(["--out-dir", str(ensure_safe_path(out_dir, config, must_exist=False))])
    if not (ep_dir or (proj_dir and episode) or out_dir):
        raise ValueError("必须提供 episode_dir 或 (project_dir + episode)")


def _build_ext_simple(subcmd: str) -> StepBuilder:
    def _builder(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
        cmd = [sys.executable, "-X", "utf8", _ext_bridge_script(config), subcmd]
        _append_episode_flags(cmd, params, config)
        if subcmd == "status":
            cmd.append("--json")
        return cmd, config.workspace_root

    return _builder


def _build_ext_run_p2_qc(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    cmd = [sys.executable, "-X", "utf8", _ext_bridge_script(config), "run-p2-qc"]
    _append_episode_flags(cmd, params, config)
    backend = _opt_str(params, "qc_backend") or "openai_api"
    if backend not in {"openai_api"}:
        raise ValueError("run-p2-qc 仅允许使用 openai_api (api_vision / gpt-6.3-astra)，gemini_relay 已弃用")
    cmd.extend(["--qc-backend", backend])
    if params.get("batch_id"):
        cmd.extend(["--batch-id", str(params["batch_id"])])
    if params.get("round_num"):
        cmd.extend(["--round", str(int(params["round_num"]))])
    return cmd, config.workspace_root


def _build_ext_pack_p2_qc(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    cmd = [sys.executable, "-X", "utf8", _ext_bridge_script(config), "pack-p2-qc"]
    _append_episode_flags(cmd, params, config)
    if params.get("batch_id"):
        cmd.extend(["--batch-id", str(params["batch_id"])])
    if params.get("round_num"):
        cmd.extend(["--round", str(int(params["round_num"]))])
    return cmd, config.workspace_root


def _build_ext_apply_p2_qc(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    cmd = [sys.executable, "-X", "utf8", _ext_bridge_script(config), "apply-p2-qc"]
    _append_episode_flags(cmd, params, config)
    if params.get("batch_id"):
        cmd.extend(["--batch-id", str(params["batch_id"])])
    if params.get("round_num"):
        cmd.extend(["--round", str(int(params["round_num"]))])
    return cmd, config.workspace_root


def _build_hist_qc_frames(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        _ext_bridge_script(config),
        "hist-qc-frames",
        "--shot-id",
        _req_str(params, "shot_id"),
        "--orig-first",
        str(ensure_safe_path(_req_str(params, "orig_first"), config, must_exist=True)),
        "--orig-last",
        str(ensure_safe_path(_req_str(params, "orig_last"), config, must_exist=True)),
        "--gen-first",
        str(ensure_safe_path(_req_str(params, "gen_first"), config, must_exist=True)),
        "--gen-last",
        str(ensure_safe_path(_req_str(params, "gen_last"), config, must_exist=True)),
        "--out-json",
        str(ensure_safe_path(_req_str(params, "out_json"), config, must_exist=False, for_write=True)),
    ]
    portraits = params.get("portraits") or []
    if isinstance(portraits, str):
        portraits = [portraits]
    for pt in portraits:
        cmd.extend(["--portrait", str(ensure_safe_path(pt, config, must_exist=True))])
    return cmd, config.workspace_root


def _build_hist_qc_video(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        _ext_bridge_script(config),
        "hist-qc-video",
        "--shot-id",
        _req_str(params, "shot_id"),
        "--orig-video",
        str(ensure_safe_path(_req_str(params, "orig_video"), config, must_exist=True)),
        "--gen-video",
        str(ensure_safe_path(_req_str(params, "gen_video"), config, must_exist=True)),
        "--out-dir",
        str(ensure_safe_path(_req_str(params, "out_dir"), config, must_exist=False, for_write=True)),
    ]
    if params.get("manifest"):
        cmd.extend(["--manifest", str(ensure_safe_path(params["manifest"], config, must_exist=True))])
    profile = _opt_str(params, "profile")
    if profile:
        if profile not in {"historical_9x16", "historical_16x9"}:
            raise ValueError(f"不支持的 profile: {profile}")
        cmd.extend(["--profile", profile])
    if params.get("episode"):
        cmd.extend(["--episode", _opt_str(params, "episode")])
    if params.get("expected_duration_sec") is not None:
        cmd.extend(["--expected-duration-sec", str(float(params["expected_duration_sec"]))])
    if params.get("l4_0_only"):
        cmd.append("--l4-0-only")
    if params.get("skip_l4_1"):
        cmd.append("--skip-l4-1")
    if params.get("skip_l4_2"):
        cmd.append("--skip-l4-2")
    if params.get("stop_on_l4_1_fail"):
        cmd.append("--stop-on-l4-1-fail")
    return cmd, config.workspace_root


def _build_hist_qc_batch(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    batch_json_raw = _opt_str(params, "batch_json")
    if not batch_json_raw and params.get("work_dir"):
        wd = ensure_safe_path(_req_str(params, "work_dir"), config, must_exist=True)
        for cand in ("batch_qc.json", "qc_batch.json", "web_qc_batch.json"):
            if (wd / cand).is_file():
                batch_json_raw = str(wd / cand)
                break
    if not batch_json_raw:
        raise ValueError("hist_qc_batch 缺少必填参数: batch_json（或含 batch_qc.json 的 work_dir）")
    out_dir_raw = _opt_str(params, "out_dir")
    if not out_dir_raw:
        raise ValueError("hist_qc_batch 缺少必填参数: out_dir")
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        _ext_bridge_script(config),
        "hist-qc-batch",
        "--batch-json",
        str(ensure_safe_path(batch_json_raw, config, must_exist=True)),
        "--out-dir",
        str(ensure_safe_path(out_dir_raw, config, must_exist=False, for_write=True)),
    ]
    profile = _opt_str(params, "profile")
    if profile:
        if profile not in {"historical_9x16", "historical_16x9"}:
            raise ValueError(f"不支持的 profile: {profile}")
        cmd.extend(["--profile", profile])
    if params.get("episode"):
        cmd.extend(["--episode", _opt_str(params, "episode")])
    if params.get("qc_workers") is not None:
        workers = int(params["qc_workers"])
        if not 1 <= workers <= 6:
            raise ValueError("qc_workers 必须在 1..6")
        cmd.extend(["--qc-workers", str(workers)])
    if params.get("l4_0_only"):
        cmd.append("--l4-0-only")
    if params.get("skip_l4_1"):
        cmd.append("--skip-l4-1")
    if params.get("skip_l4_2"):
        cmd.append("--skip-l4-2")
    if params.get("stop_on_l4_1_fail"):
        cmd.append("--stop-on-l4-1-fail")
    return cmd, config.workspace_root


def _build_doctor(subcmd: str) -> StepBuilder:
    def _builder(_params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
        return [sys.executable, "-X", "utf8", _ext_bridge_script(config), subcmd], config.workspace_root

    return _builder


def _build_run_unittest(params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    test_dir_raw = _opt_str(params, "test_dir") or "tools/supervisor_mcp/tests"
    test_dir = ensure_safe_path(test_dir_raw, config, must_exist=True)
    # 严禁在工作区之外执行 unittest
    ws_norm = os.path.normcase(str(config.workspace_root.resolve()))
    td_norm = os.path.normcase(str(test_dir))
    if not td_norm.startswith(ws_norm):
        raise ValueError(f"测试目录必须在工作区内: {test_dir}")
    pattern = _opt_str(params, "pattern") or "test_*.py"
    return [
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "unittest",
        "discover",
        "-s",
        str(test_dir),
        "-p",
        pattern,
        "-b",
    ], config.workspace_root


def _build_sop_lint(_params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    script = (
        config.workspace_root
        / ".agents"
        / "skills"
        / "video-recreation"
        / "scripts"
        / "sop_lint.py"
    ).resolve()
    return [sys.executable, "-X", "utf8", str(script)], config.workspace_root


def _build_git_diff_stat(_params: dict[str, Any], config: SupervisorConfig) -> tuple[list[str], Path]:
    return ["git", "status", "-s", "--untracked-files=normal"], config.workspace_root


LOCAL_STEP_REGISTRY: dict[str, dict[str, Any]] = {
    "ext_status": {"builder": _build_ext_simple("status"), "timeout": 90.0, "description": "扫描单集 0agy 磁盘断点"},
    "ext_validate_p1": {"builder": _build_ext_simple("validate-p1"), "timeout": 120.0, "description": "P1 V4.9 离线静态体检"},
    "ext_pack_p1_audit": {"builder": _build_ext_simple("pack-p1-audit"), "timeout": 240.0, "description": "打包 P1 盲审图板"},
    "ext_merge_p1_audit": {"builder": _build_ext_simple("merge-p1-audit"), "timeout": 120.0, "description": "核验 100% 盲审覆盖并合流"},
    "ext_build_w4": {"builder": _build_ext_simple("build-w4"), "timeout": 180.0, "description": "本地确定性生成 P1-W4 三表"},
    "ext_pack_p2_qc": {"builder": _build_ext_pack_p2_qc, "timeout": 240.0, "description": "打包 P2 Flow 4x 对比图板"},
    "ext_run_p2_qc": {"builder": _build_ext_run_p2_qc, "timeout": 900.0, "description": "使用 api_vision (gpt-6.3-astra) 自动 P2 选优兜底"},
    "ext_apply_p2_qc": {"builder": _build_ext_apply_p2_qc, "timeout": 120.0, "description": "校核 P2 审图 JSON 并双写回流"},
    "hist_qc_frames": {"builder": _build_hist_qc_frames, "timeout": 240.0, "description": "[historical_9x16] api_vision 首尾帧审图兜底"},
    "hist_qc_video": {"builder": _build_hist_qc_video, "timeout": 600.0, "description": "[historical_9x16] 单镜三级质检 L4-0~L4-2"},
    "hist_qc_batch": {"builder": _build_hist_qc_batch, "timeout": 1800.0, "description": "[historical_9x16] 批量成片三级质检"},
    "doctor_openai": {"builder": _build_doctor("doctor-openai"), "timeout": 60.0, "description": "巡检 GPT API (openai-compatible-gateway) 可用性"},
    "doctor_api": {"builder": _build_doctor("doctor-api"), "timeout": 60.0, "description": "巡检官方 Gemini API 视频通道"},
    "run_unittest": {"builder": _build_run_unittest, "timeout": 300.0, "description": "运行指定工作区目录单元测试（代码工单验收）"},
    "run_sop_lint": {"builder": _build_sop_lint, "timeout": 120.0, "description": "只读执行视频复刻 SOP 一致性检查"},
    "git_diff_stat": {"builder": _build_git_diff_stat, "timeout": 30.0, "description": "只读检查当前工作区改动清单"},
}


def validate_command_args(argv: list[str]) -> None:
    if not argv:
        raise ValueError("命令参数列表不能为空")
    for token in argv:
        low = str(token).strip().lower()
        if low in FORBIDDEN_CLI_FLAGS:
            raise ValueError(f"安全红线拦截：禁止使用绕过门禁参数 {token}")


def _emit_board_event_safe(
    config: SupervisorConfig,
    *,
    job_id: str,
    step_name: str,
    status: str,
    summary: str,
) -> None:
    try:
        for candidate in (str(config.workspace_root), str(config.workspace_root / "tools")):
            if candidate not in sys.path:
                sys.path.insert(0, candidate)
        from ext_collab.agent_board import append_board_event

        append_board_event(
            {
                "worker": "local_script",
                "task_id": job_id,
                "stage": f"supervisor:{step_name}",
                "status": status,
                "message": redact_secrets(summary)[:400],
            }
        )
    except Exception:
        # 看板上报失败不得阻断主业务执行
        pass


async def execute_http_step_bg(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    run_id: str,
    job_id: str,
    step_name: str,
    payload: dict[str, Any],
) -> None:
    spec = config.api_step_registry[step_name]
    headers = {"Content-Type": "application/json"}
    auth_env = str(spec.get("auth_env") or "")
    if auth_env and os.environ.get(auth_env):
        headers["Authorization"] = f"Bearer {os.environ[auth_env]}"

    store.update_step_run(run_id, status="RUNNING")
    _emit_board_event_safe(config, job_id=job_id, step_name=step_name, status="running", summary=f"HTTP step {step_name} started")
    try:
        async with httpx.AsyncClient(timeout=float(spec.get("timeout", 30.0))) as client:
            resp = await client.request(
                str(spec["method"]),
                str(spec["url"]),
                json=payload,
                headers=headers,
            )
            result = {
                "status_code": resp.status_code,
                "body": redact_secrets(resp.text[:4000]),
            }
            status = "SUCCEEDED" if 200 <= resp.status_code < 300 else "FAILED"
            err = "" if status == "SUCCEEDED" else f"HTTP {resp.status_code}"
            store.update_step_run(run_id, status=status, response_obj=result, error=err)
            _emit_board_event_safe(config, job_id=job_id, step_name=step_name, status="done" if status == "SUCCEEDED" else "error", summary=err or f"HTTP {resp.status_code}")
    except Exception as exc:
        err_msg = redact_secrets(str(exc))[:1000]
        store.update_step_run(run_id, status="FAILED", error=err_msg)
        _emit_board_event_safe(config, job_id=job_id, step_name=step_name, status="error", summary=err_msg)


async def execute_local_step_bg(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    run_id: str,
    job_id: str,
    step_name: str,
    argv: list[str],
    cwd: Path,
    timeout: float,
) -> None:
    store.update_step_run(run_id, status="RUNNING")
    _emit_board_event_safe(config, job_id=job_id, step_name=step_name, status="running", summary=f"Local step {step_name} started")
    started = time.time()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            err_msg = f"步骤超时 ({timeout:.0f}s): {step_name}"
            store.update_step_run(
                run_id,
                status="FAILED",
                response_obj={"exit_code": -1, "elapsed_sec": round(time.time() - started, 2)},
                error=err_msg,
            )
            _emit_board_event_safe(config, job_id=job_id, step_name=step_name, status="error", summary=err_msg)
            return

        stdout_text = redact_secrets(stdout_b.decode("utf-8", errors="replace"))
        stderr_text = redact_secrets(stderr_b.decode("utf-8", errors="replace"))
        parsed_json = None
        stripped = stdout_text.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed_json = json.loads(stripped)
            except json.JSONDecodeError:
                parsed_json = None

        exit_code = int(proc.returncode or 0)
        status = "SUCCEEDED" if exit_code == 0 else "FAILED"
        err = "" if exit_code == 0 else (stderr_text[-800:] or stdout_text[-800:] or f"exit_code={exit_code}")
        response_obj = {
            "exit_code": exit_code,
            "elapsed_sec": round(time.time() - started, 2),
            "stdout_tail": stdout_text[-4000:],
            "stderr_tail": stderr_text[-2000:],
            "parsed_json": parsed_json,
        }
        store.update_step_run(run_id, status=status, response_obj=response_obj, error=err)
        store.record_heartbeat(job_id)
        _emit_board_event_safe(
            config,
            job_id=job_id,
            step_name=step_name,
            status="done" if status == "SUCCEEDED" else "error",
            summary=f"{step_name} exit={exit_code} ({response_obj['elapsed_sec']}s)",
        )
    except Exception as exc:
        err_msg = redact_secrets(str(exc))[:1000]
        store.update_step_run(run_id, status="FAILED", error=err_msg)
        _emit_board_event_safe(config, job_id=job_id, step_name=step_name, status="error", summary=err_msg)


async def execute_gpt_task_bg(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    run_id: str,
    job_id: str,
    kwargs: dict[str, Any],
) -> None:
    store.update_step_run(run_id, status="RUNNING")
    try:
        result = await asyncio.to_thread(run_gpt_request, config, **kwargs)
        store.update_step_run(run_id, status="SUCCEEDED", response_obj=result, error="")
        store.record_heartbeat(job_id)
    except Exception as exc:
        err_msg = redact_secrets(str(exc))[:1500]
        store.update_step_run(
            run_id,
            status="FAILED",
            response_obj={"ok": False, "error": err_msg},
            error=err_msg,
        )
        store.record_heartbeat(job_id)


async def execute_gpt_vision_batch_bg(
    store: SupervisorStore,
    config: SupervisorConfig,
    *,
    run_id: str,
    job_id: str,
    kwargs: dict[str, Any],
) -> None:
    store.update_step_run(run_id, status="RUNNING")
    try:
        result = await asyncio.to_thread(run_gpt_vision_batch, config, **kwargs)
        status = "SUCCEEDED" if result.get("ok") else "FAILED"
        err = "" if result.get("ok") else f"批量审图存在 {result.get('failed')} 项失败"
        store.update_step_run(run_id, status=status, response_obj=result, error=err)
        store.record_heartbeat(job_id)
    except Exception as exc:
        err_msg = redact_secrets(str(exc))[:1500]
        store.update_step_run(
            run_id,
            status="FAILED",
            response_obj={"ok": False, "error": err_msg},
            error=err_msg,
        )
        store.record_heartbeat(job_id)
