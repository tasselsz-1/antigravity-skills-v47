#!/usr/bin/env python3
"""Pipeline Supervisor MCP Server (OAuth 2.1 + Streamable HTTP + Automated Monitoring & Review)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode, urlparse

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Mount, Route

from . import __version__
from .config import SupervisorConfig, ensure_safe_path, redact_secrets
from .gpt_runner import get_api_channel_status as _get_api_channel_status
from .inspectors import inspect_job_health as _inspect_job_health
from .inspectors import list_workspace_activity as _list_workspace_activity
from .inspectors import list_workspace_files as _list_workspace_files
from .review_gate import confirm_vision_probe as _confirm_vision_probe
from .review_gate import create_vision_probe as _create_vision_probe
from .review_gate import fetch_review_images as _fetch_review_images
from .review_gate import read_review_bundle as _read_review_bundle
from .review_gate import submit_review_decision as _submit_review_decision
from .steps import (
    LOCAL_STEP_REGISTRY,
    execute_gpt_task_bg,
    execute_gpt_vision_batch_bg,
    execute_http_step_bg,
    execute_local_step_bg,
    validate_command_args,
)
from .storage import ALLOWED_JOB_TYPES, ALLOWED_REVIEW_MODES, ALLOWED_STAGES, SupervisorStore


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(computed, code_challenge)


class PureASGIOAuthGate:
    """Pure ASGI OAuth Bearer gate on /mcp without buffering streaming responses."""

    def __init__(self, app, store: SupervisorStore, public_base_url: str) -> None:
        self.app = app
        self.store = store
        self.public_base_url = public_base_url

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            auth_val = headers.get(b"authorization", b"").decode("latin1")
            token = auth_val[7:].strip() if auth_val.lower().startswith("bearer ") else ""
            valid = False
            if token:
                with self.store.connect() as conn:
                    row = conn.execute(
                        "SELECT expires_at FROM oauth_tokens WHERE access_token = ?",
                        (token,),
                    ).fetchone()
                    if row and row["expires_at"] > time.time():
                        valid = True
            if not valid:
                www_auth = (
                    f'Bearer resource_metadata="{self.public_base_url}/.well-known/oauth-protected-resource"'
                )
                resp = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": www_auth},
                )
                await resp(scope, receive, send)
                return
            # MCP Streamable HTTP 2025-11-25: stateless servers without a standalone SSE stream
            # MUST return 405 Method Not Allowed to GET /mcp instead of holding an empty 200 SSE
            # stream open until client/proxy 300s timeout (which stalls Gemini Web "Connecting...").
            if str(scope.get("method", "")).upper() == "GET":
                resp = JSONResponse(
                    {"error": "Method Not Allowed: stateless MCP server does not expose a standalone GET SSE stream"},
                    status_code=405,
                    headers={"Allow": "POST, DELETE"},
                )
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_mcp_instance(config: SupervisorConfig, store: SupervisorStore) -> FastMCP:
    public_host = urlparse(config.public_base_url).netloc
    allowed_hosts = ["127.0.0.1:*", "localhost:*", "testserver", "testserver:*"]
    if public_host:
        allowed_hosts.insert(0, f"{public_host}:*")
        allowed_hosts.insert(0, public_host)

    mcp = FastMCP(
        "PipelineSupervisorMCP",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
        ),
    )

    bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn_bg(coro: Any) -> asyncio.Task[Any]:
        t = asyncio.create_task(coro)
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)
        return t

    def _ensure_web_job(
        job_id: str,
        *,
        default_prefix: str,
        title: str,
        job_type: str,
        work_dir: str = "",
        episode_dir: str = "",
        review_mode: str = "",
        require_review_gate: bool = False,
        payload: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        jid = str(job_id or "").strip()
        if jid:
            existing = store.get_job(jid)
            if existing:
                return jid, existing
            created = store.upsert_job(
                job_id=jid,
                title=title or jid,
                payload=payload or {"origin": "gemini_web"},
                job_type=job_type,
                work_dir=work_dir,
                episode_dir=episode_dir,
                review_mode=review_mode or config.default_review_mode,
                require_review_gate=require_review_gate,
                max_retries=config.max_auto_retries,
                stage="IN_PROGRESS",
            )
            return jid, created
        auto_id = f"{default_prefix}_{int(time.time())}_{secrets.token_hex(3)}"
        created = store.upsert_job(
            job_id=auto_id,
            title=title or auto_id,
            payload=payload or {"origin": "gemini_web"},
            job_type=job_type,
            work_dir=work_dir,
            episode_dir=episode_dir,
            review_mode=review_mode or config.default_review_mode,
            require_review_gate=require_review_gate,
            max_retries=config.max_auto_retries,
            stage="IN_PROGRESS",
        )
        return auto_id, created

    # ===== 0. 网页端直接发包、目录探索与 GPT/SecondaryAPI 通道直调 =====
    @mcp.tool()
    def create_job(
        title: str,
        job_type: str = "gpt_task",
        job_id: str = "",
        work_dir: str = "",
        episode_dir: str = "",
        review_mode: str = "",
        require_review_gate: bool = False,
        stage: str = "PENDING",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """由网页端直接立项发包（零 AGY 介入）。可留空 job_id 自动生成，绑定工作目录并写入本地任务队列。"""
        try:
            safe_wd = str(ensure_safe_path(work_dir, config, must_exist=False)) if str(work_dir or "").strip() else ""
            safe_ep = str(ensure_safe_path(episode_dir, config, must_exist=False)) if str(episode_dir or "").strip() else ""
        except Exception as exc:
            return {"error": f"目录校验失败: {redact_secrets(str(exc))}"}

        jt = str(job_type or "gpt_task").strip()
        if jt not in ALLOWED_JOB_TYPES:
            return {"error": f"非法 job_type: {jt}", "allowed": sorted(ALLOWED_JOB_TYPES)}
        rm = str(review_mode or config.default_review_mode).strip()
        if rm not in ALLOWED_REVIEW_MODES:
            return {"error": f"非法 review_mode: {rm}", "allowed": sorted(ALLOWED_REVIEW_MODES)}
        st = str(stage or "PENDING").strip().upper()
        if st not in ALLOWED_STAGES:
            return {"error": f"非法 stage: {st}", "allowed": sorted(ALLOWED_STAGES)}

        resolved_id = str(job_id or "").strip() or f"web_{jt}_{int(time.time())}_{secrets.token_hex(3)}"
        merged_payload = dict(payload or {})
        merged_payload.setdefault("origin", "gemini_web")
        return store.upsert_job(
            job_id=resolved_id,
            title=str(title or resolved_id).strip(),
            payload=merged_payload,
            job_type=jt,
            work_dir=safe_wd,
            episode_dir=safe_ep,
            review_mode=rm,
            require_review_gate=bool(require_review_gate),
            max_retries=config.max_auto_retries,
            stage=st,
        )

    @mcp.tool()
    def list_workspace_files(
        directory: str = "",
        pattern: str = "*",
        max_entries: int = 60,
        images_only: bool = False,
    ) -> dict[str, Any]:
        """只读浏览白名单工作区或云盘目录（用于网页端直接查找剧集目录、首尾帧、拼板图、报告并直接发包）。"""
        try:
            return _list_workspace_files(
                config,
                directory=directory,
                pattern=pattern,
                max_entries=max_entries,
                images_only=images_only,
            )
        except Exception as exc:
            return {"error": redact_secrets(str(exc))}

    @mcp.tool()
    def get_api_channel_status() -> dict[str, Any]:
        """零联网查询 GPT API 主力通道（openai-compatible-gateway · 私有配置共享并发池与单工作区预算）与 SecondaryAPI 备用通道（独立并发池（私有配置） · 私有配置高峰窗口硬禁发）实时状态。"""
        try:
            return _get_api_channel_status(config)
        except Exception as exc:
            return {"error": redact_secrets(str(exc))}

    @mcp.tool()
    async def submit_gpt_task(
        prompt: str,
        image_paths: list[str] | None = None,
        system_prompt: str = "",
        job_id: str = "",
        title: str = "",
        model: str = "",
        secondary_api_model: str = "",
        reasoning_effort: str = "",
        backend: str = "auto",
        expect_json: bool = False,
        out_path: str = "",
        timeout_sec: float = 240.0,
        wait_sec: float = 15.0,
    ) -> dict[str, Any]:
        """网页端直接调用 GPT API 执行文本任务或高清多图审图（主力 openai-compatible-gateway gpt-6.3-astra，批量默认 high / 深度核查支持 max 走 /v1/responses SSE；非高峰期自动备用 SecondaryAPI gpt-6.1-sol，configurable_peak_window硬禁发）。支持自动建单、落盘与短等直返（超时不取消，转 run_id 异步轮询）。"""
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            return {"error": "prompt 不能为空"}
        backend_norm = str(backend or "auto").strip().lower()
        if backend_norm not in {"auto", "openai_api", "secondary_api"}:
            return {"error": f"无效 backend: {backend}（仅支持 auto / openai_api / secondary_api）"}

        raw_imgs = list(image_paths or [])
        if len(raw_imgs) > config.max_gpt_images:
            return {"error": f"单次最多附带 {config.max_gpt_images} 张图片（当前 {len(raw_imgs)} 张），请分页或改用 submit_gpt_vision_batch"}
        try:
            validated_imgs = [str(ensure_safe_path(p, config, must_exist=True)) for p in raw_imgs]
            validated_out = (
                str(ensure_safe_path(out_path, config, must_exist=False, for_write=True))
                if str(out_path or "").strip()
                else ""
            )
        except Exception as exc:
            return {"error": f"路径校验失败: {redact_secrets(str(exc))}"}

        is_vision = bool(validated_imgs)
        resolved_job_id, _ = _ensure_web_job(
            job_id,
            default_prefix="web_vision" if is_vision else "web_gpt",
            title=title or (f"网页端 GPT 审图 ({len(validated_imgs)}图)" if is_vision else "网页端 GPT 直调任务"),
            job_type="vision_audit" if is_vision else "gpt_task",
            work_dir=str(ensure_safe_path(validated_out, config).parent) if validated_out else "",
            review_mode="api_vision_only" if is_vision else "text_only",
            require_review_gate=False,
            payload={
                "origin": "gemini_web",
                "backend": backend_norm,
                "image_count": len(validated_imgs),
                "out_path": validated_out,
            },
        )
        step_name = "gpt_vision" if is_vision else "gpt_text"
        run_id = store.create_step_run(
            resolved_job_id,
            step_name,
            {
                "backend": backend_norm,
                "model": model or config.default_gpt_model,
                "secondary_api_model": secondary_api_model or config.default_secondary_api_model,
                "reasoning_effort": reasoning_effort or config.default_gpt_reasoning_effort,
                "image_paths": validated_imgs,
                "expect_json": bool(expect_json),
                "out_path": validated_out,
                "prompt_preview": clean_prompt[:300],
            },
        )
        task_kwargs = {
            "prompt": clean_prompt,
            "system_prompt": system_prompt,
            "image_paths": validated_imgs,
            "model": model,
            "secondary_api_model": secondary_api_model,
            "reasoning_effort": reasoning_effort,
            "backend": backend_norm,
            "expect_json": bool(expect_json),
            "out_path": validated_out,
            "timeout_sec": float(timeout_sec or 240.0),
            "task_label": title or resolved_job_id,
        }
        task = _spawn_bg(
            execute_gpt_task_bg(
                store,
                config,
                run_id=run_id,
                job_id=resolved_job_id,
                kwargs=task_kwargs,
            )
        )
        wait_clamped = max(0.0, min(float(wait_sec if wait_sec is not None else 15.0), 25.0))
        if wait_clamped > 0:
            done, _ = await asyncio.wait({task}, timeout=wait_clamped)
            if task in done:
                rec = store.get_step_run(run_id) or {}
                return {
                    "run_id": run_id,
                    "job_id": resolved_job_id,
                    "step_name": step_name,
                    "status": rec.get("status", "SUCCEEDED"),
                    "completed_inline": True,
                    "result": rec.get("response"),
                    "error": rec.get("error", ""),
                }
        return {
            "run_id": run_id,
            "job_id": resolved_job_id,
            "step_name": step_name,
            "status": "RUNNING",
            "completed_inline": False,
            "message": f"GPT 任务已在后台执行（主力 openai-compatible-gateway + 备用 SecondaryAPI），请调用 get_step_status('{run_id}') 查询结果。",
        }

    @mcp.tool()
    async def submit_gpt_vision_batch(
        items: list[dict[str, Any]],
        system_prompt: str = "",
        default_prompt: str = "",
        job_id: str = "",
        title: str = "",
        model: str = "",
        secondary_api_model: str = "",
        reasoning_effort: str = "",
        backend: str = "auto",
        expect_json: bool = True,
        max_concurrency: int = 3,
        out_jsonl: str = "",
        timeout_sec: float = 240.0,
    ) -> dict[str, Any]:
        """批量异步派发多镜 GPT 视觉审图/文本任务（最多30项，并发1-5受私有配置共享并发锁与单工作区预算保护，支持 JSONL 断点续跑与 SecondaryAPI 非高峰自动备用）。"""
        if not isinstance(items, list) or not items:
            return {"error": "items 必须为非空列表"}
        if len(items) > config.max_gpt_batch_items:
            return {"error": f"单批最多 {config.max_gpt_batch_items} 项（当前 {len(items)} 项）"}
        backend_norm = str(backend or "auto").strip().lower()
        if backend_norm not in {"auto", "openai_api", "secondary_api"}:
            return {"error": f"无效 backend: {backend}（仅支持 auto / openai_api / secondary_api）"}

        try:
            validated_jsonl = (
                str(ensure_safe_path(out_jsonl, config, must_exist=False, for_write=True))
                if str(out_jsonl or "").strip()
                else ""
            )
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    raise ValueError(f"items[{idx}] 必须是对象")
                if not str(item.get("prompt") or default_prompt or "").strip():
                    raise ValueError(f"items[{idx}] 缺少 prompt（也未提供 default_prompt）")
                imgs = item.get("image_paths") or []
                if isinstance(imgs, str):
                    imgs = [imgs]
                if len(imgs) > config.max_gpt_images:
                    raise ValueError(f"items[{idx}] 图片数超出上限 {config.max_gpt_images}")
                for p in imgs:
                    ensure_safe_path(p, config, must_exist=True)
                if str(item.get("out_path") or "").strip():
                    ensure_safe_path(item["out_path"], config, must_exist=False, for_write=True)
        except Exception as exc:
            return {"error": f"批量参数校验失败: {redact_secrets(str(exc))}"}

        resolved_job_id, _ = _ensure_web_job(
            job_id,
            default_prefix="web_batch_qc",
            title=title or f"网页端 GPT 批量审图 ({len(items)}项)",
            job_type="vision_audit",
            work_dir=str(ensure_safe_path(validated_jsonl, config).parent) if validated_jsonl else "",
            review_mode="api_vision_only",
            require_review_gate=False,
            payload={
                "origin": "gemini_web",
                "backend": backend_norm,
                "item_count": len(items),
                "out_jsonl": validated_jsonl,
            },
        )
        run_id = store.create_step_run(
            resolved_job_id,
            "gpt_vision_batch",
            {
                "backend": backend_norm,
                "item_count": len(items),
                "max_concurrency": max(1, min(int(max_concurrency or 3), config.max_gpt_batch_concurrency)),
                "out_jsonl": validated_jsonl,
            },
        )
        batch_kwargs = {
            "items": items,
            "system_prompt": system_prompt,
            "default_prompt": default_prompt,
            "model": model,
            "secondary_api_model": secondary_api_model,
            "reasoning_effort": reasoning_effort,
            "backend": backend_norm,
            "expect_json": bool(expect_json),
            "max_concurrency": max_concurrency,
            "out_jsonl": validated_jsonl,
            "timeout_sec": float(timeout_sec or 240.0),
        }
        _spawn_bg(
            execute_gpt_vision_batch_bg(
                store,
                config,
                run_id=run_id,
                job_id=resolved_job_id,
                kwargs=batch_kwargs,
            )
        )
        return {
            "run_id": run_id,
            "job_id": resolved_job_id,
            "step_name": "gpt_vision_batch",
            "status": "QUEUED",
            "item_count": len(items),
            "out_jsonl": validated_jsonl,
            "message": f"批量任务已入队，请调用 get_step_status('{run_id}') 查询进度与结果。",
        }

    # ===== 1. 兼容既有 5 个核心工具 =====
    @mcp.tool()
    def get_pending_jobs(limit: int = 10, job_type: str = "") -> dict[str, Any]:
        """查询待处理或进行中的任务队列（供 Gemini 网页端或定时巡检调用）。"""
        jobs = store.list_jobs(include_closed=False, job_type=job_type.strip() or None, limit=limit)
        return {
            "count": len(jobs),
            "jobs": jobs,
            "registered_steps": list(config.api_step_registry.keys()),
            "registered_local_steps": sorted(LOCAL_STEP_REGISTRY.keys()),
            "web_vision_capability": store.get_meta("web_vision_capability", "unknown"),
        }

    @mcp.tool()
    def get_job_detail(job_id: str) -> dict[str, Any]:
        """查看单个任务的完整输入参数、当前阶段、最近步骤与审核记录。"""
        job = store.get_job(job_id)
        if not job:
            return {"error": f"任务不存在: {job_id}"}
        return job

    @mcp.tool()
    async def submit_api_step(
        job_id: str,
        step_name: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """异步提交一个白名单 HTTP API 步骤并立即返回 run_id；随后调用 get_step_status 查询。"""
        if step_name not in config.api_step_registry:
            return {
                "error": f"未注册的 HTTP 步骤: {step_name}",
                "allowed_steps": list(config.api_step_registry.keys()),
            }
        if not store.get_job(job_id):
            return {"error": f"任务不存在: {job_id}"}

        active = store.find_active_step_run(job_id, step_name)
        if active:
            return {**active, "deduplicated": True, "message": "同步骤已在运行中，复用当前 run_id"}

        run_id = store.create_step_run(job_id, step_name, payload or {})
        _spawn_bg(
            execute_http_step_bg(
                store,
                config,
                run_id=run_id,
                job_id=job_id,
                step_name=step_name,
                payload=payload or {},
            )
        )
        return {"run_id": run_id, "job_id": job_id, "step_name": step_name, "status": "QUEUED"}

    @mcp.tool()
    def get_step_status(run_id: str) -> dict[str, Any]:
        """查询异步步骤（HTTP 或本地白名单脚本）的执行状态、返回体或报错信息。"""
        data = store.get_step_run(run_id)
        if not data:
            return {"error": f"run_id 不存在: {run_id}"}
        return data

    @mcp.tool()
    def update_job_stage(
        job_id: str,
        next_stage: str,
        summary: str = "",
        needs_human_qc: bool = False,
    ) -> dict[str, Any]:
        """推进任务阶段（PENDING/IN_PROGRESS/READY_FOR_QC/NEEDS_FIX/DONE/FAILED/CANCELLED）。开启审核硬门禁的任务需先过 submit_review_decision 方可置 DONE。"""
        return store.update_job_stage(
            job_id=job_id,
            next_stage=next_stage,
            summary=summary,
            needs_human_qc=needs_human_qc,
            enforce_gate=True,
        )

    # ===== 2. 新增：自动监察 & 白名单推进工具 =====
    @mcp.tool()
    def get_supervisor_capabilities() -> dict[str, Any]:
        """查询 Supervisor 版本、直接发包能力、GPT主力/SecondaryAPI备用通道配置、白名单本地步骤与网页端视觉探针状态。"""
        return {
            "version": __version__,
            "direct_web_dispatch": True,
            "workspace_root": str(config.workspace_root),
            "web_vision_capability": store.get_meta("web_vision_capability", "unknown"),
            "default_review_mode": config.default_review_mode,
            "gpt_channels": {
                "primary": {"backend": "openai_api", "default_model": config.default_gpt_model, "concurrency_pool": 20},
                "backup": {
                    "backend": "secondary_api",
                    "default_model": config.default_secondary_api_model,
                    "concurrency_pool": 5,
                    "peak_block_cst": "configurable_peak_window",
                },
                "max_images_per_call": config.max_gpt_images,
                "max_batch_items": config.max_gpt_batch_items,
            },
            "gflow_managed_locally": True,
            "http_steps": list(config.api_step_registry.keys()),
            "local_steps": {
                name: {"timeout": spec["timeout"], "description": spec["description"]}
                for name, spec in sorted(LOCAL_STEP_REGISTRY.items())
            },
        }

    @mcp.tool()
    def inspect_job_health(job_id: str) -> dict[str, Any]:
        """深度监察单个发包任务的磁盘产物、看板遥测、进程锁与日志尾行，输出健康度与推荐动作。"""
        job = store.get_job(job_id)
        if not job:
            return {"error": f"任务不存在: {job_id}"}
        return _inspect_job_health(job, config)

    @mcp.tool()
    def list_workspace_activity(limit: int = 10) -> dict[str, Any]:
        """扫描工作区活跃发包态势（近期 codex_sol 工单与本地看板并发池），即使未手动注册任务单也可监察。"""
        return _list_workspace_activity(config, limit=limit)

    @mcp.tool()
    async def submit_local_step(
        step_name: str,
        job_id: str = "",
        params: dict[str, Any] | None = None,
        is_retry: bool = False,
    ) -> dict[str, Any]:
        """异步触发白名单本地脚本步骤（支持留空 job_id 自动立项；sys.executable 参数列表，禁 arbitrary shell，禁 --force-local）并立即返回 run_id。"""
        if step_name not in LOCAL_STEP_REGISTRY:
            return {
                "error": f"未注册的本地白名单步骤: {step_name}",
                "allowed_local_steps": sorted(LOCAL_STEP_REGISTRY.keys()),
            }
        merged_params = dict(params or {})
        if str(job_id or "").strip():
            job = store.get_job(job_id)
            if not job:
                return {"error": f"任务不存在: {job_id}"}
            resolved_job_id = job_id
        else:
            resolved_job_id, job = _ensure_web_job(
                "",
                default_prefix=f"web_{step_name}",
                title=f"网页端直发 · {step_name}",
                job_type="historical_9x16" if step_name.startswith("hist_") else ("ext_collab" if step_name.startswith("ext_") else "generic"),
                work_dir=str(merged_params.get("work_dir") or ""),
                episode_dir=str(merged_params.get("episode_dir") or ""),
                payload={"origin": "gemini_web", "step_name": step_name},
            )

        if is_retry:
            cur_retry = int(job.get("retry_count") or 0)
            max_retry = int(job.get("max_retries") if job.get("max_retries") is not None else config.max_auto_retries)
            if cur_retry >= max_retry:
                return {
                    "error": f"RETRY_LIMIT_EXCEEDED: 已达最大自动重试次数 ({cur_retry}/{max_retry})，请标记 FAILED 并通知人类介入",
                    "job_id": resolved_job_id,
                }

        active = store.find_active_step_run(resolved_job_id, step_name)
        if active:
            return {**active, "deduplicated": True, "message": "同步骤已在运行中，复用当前 run_id"}

        spec = LOCAL_STEP_REGISTRY[step_name]
        if not merged_params.get("episode_dir") and job.get("episode_dir"):
            merged_params["episode_dir"] = job["episode_dir"]
        if not merged_params.get("work_dir") and job.get("work_dir"):
            merged_params["work_dir"] = job["work_dir"]

        try:
            argv, cwd = spec["builder"](merged_params, config)
            validate_command_args(argv)
        except Exception as exc:
            return {"error": f"参数校验失败: {redact_secrets(str(exc))}"}

        if is_retry:
            store.increment_retry(resolved_job_id)

        run_id = store.create_step_run(resolved_job_id, step_name, {"params": merged_params, "argv": argv})
        _spawn_bg(
            execute_local_step_bg(
                store,
                config,
                run_id=run_id,
                job_id=resolved_job_id,
                step_name=step_name,
                argv=argv,
                cwd=cwd,
                timeout=float(spec.get("timeout", 300.0)),
            )
        )
        return {
            "run_id": run_id,
            "job_id": resolved_job_id,
            "step_name": step_name,
            "status": "QUEUED",
            "timeout": spec["timeout"],
        }

    # ===== 3. 新增：网页端自动审核（文本 + 视觉探针 + ImageContent 审图 + 硬门禁回流） =====
    @mcp.tool()
    def read_review_bundle(
        job_id: str = "",
        target_path: str = "",
        page: int = 1,
        page_chars: int = 6000,
    ) -> dict[str, Any]:
        """分页读取任务或指定路径的待审文本/报告/收据/脚本摘要（自动脱敏）。不传 target_path 时自动列出该任务可审核文件清单。"""
        try:
            return _read_review_bundle(store, config, job_id=job_id, target_path=target_path, page=page, page_chars=page_chars)
        except Exception as exc:
            return {"error": redact_secrets(str(exc))}

    @mcp.tool()
    def vision_probe():
        """发送一张带随机 4 位数字与几何图形的校验图（MCP ImageContent），实测当前 Gemini 网页端连接器是否支持直看图。"""
        return _create_vision_probe(store)

    @mcp.tool()
    def confirm_vision_probe(
        observed_code: str = "",
        observed_shapes: str = "",
        can_see_image: bool = True,
    ) -> dict[str, Any]:
        """回传 vision_probe 看到的 4 位数字以锁定视觉审图轨道（supported=网页端直审优先 / unsupported=自动切 GPT API 主力+SecondaryAPI备用）。"""
        return _confirm_vision_probe(
            store,
            observed_code=observed_code,
            observed_shapes=observed_shapes,
            can_see_image=can_see_image,
        )

    @mcp.tool()
    def fetch_review_images(
        job_id: str = "",
        image_paths: list[str] | None = None,
        directory: str = "",
        page: int = 1,
        max_images: int = 4,
    ):
        """按页读取白名单目录内待审拼板图/首尾帧，以标准 MCP ImageContent 返回供网页端直审；若探针不支持则返回 GPT API 直审指引。"""
        try:
            return _fetch_review_images(
                store,
                config,
                job_id=job_id,
                image_paths=image_paths,
                directory=directory,
                page=page,
                max_images=max_images,
            )
        except Exception as exc:
            return {"error": redact_secrets(str(exc))}

    @mcp.tool()
    def submit_review_decision(
        job_id: str,
        review_type: str,
        verdict: dict[str, Any],
        reviewer: str = "gemini-web-supervisor",
        artifact_out_path: str = "",
        update_stage: bool = True,
        shot_id: str = "",
        shard_name: str = "",
        round_num: int = 1,
        page_num: int = 1,
    ) -> dict[str, Any]:
        """提交网页端审核结论并经本机硬门禁强校核落盘（支持 historical_keyframe/historical_video/p1_audit/p2_qc/codex_delivery/worker_delivery/flow_batch/generic）。"""
        try:
            return _submit_review_decision(
                store,
                config,
                job_id=job_id,
                review_type=review_type,
                verdict=verdict,
                reviewer=reviewer,
                artifact_out_path=artifact_out_path,
                update_stage=update_stage,
                shot_id=shot_id,
                shard_name=shard_name,
                round_num=round_num,
                page_num=page_num,
            )
        except Exception as exc:
            return {"error": redact_secrets(str(exc))}

    return mcp


def build_app(config: SupervisorConfig | None = None):
    cfg = config or SupervisorConfig.from_env()
    store = SupervisorStore(
        cfg.db_path,
        static_client_id=cfg.static_client_id,
        static_client_secret=cfg.static_client_secret,
    )
    store.init_db()
    mcp = create_mcp_instance(cfg, store)
    mcp_app = mcp.streamable_http_app()

    # ===== OAuth 2.1 + PKCE + DCR =====
    async def oauth_protected_resource(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "resource": f"{cfg.public_base_url}/mcp",
                "authorization_servers": [cfg.public_base_url],
                "bearer_methods_supported": ["header"],
            }
        )

    async def oauth_authorization_server(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "issuer": cfg.public_base_url,
                "authorization_endpoint": f"{cfg.public_base_url}/oauth/authorize",
                "token_endpoint": f"{cfg.public_base_url}/oauth/token",
                "registration_endpoint": f"{cfg.public_base_url}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
                "code_challenge_methods_supported": ["S256"],
            }
        )

    async def oauth_register(request: Request) -> JSONResponse:
        body = await request.json()
        redirect_uris = body.get("redirect_uris") or []
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

        client_id = f"cli_{secrets.token_urlsafe(16)}"
        client_secret = secrets.token_urlsafe(24)
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO oauth_clients (client_id, client_secret, redirect_uris, created_at) VALUES (?, ?, ?, ?)",
                (client_id, client_secret, json.dumps(redirect_uris), time.time()),
            )
        return JSONResponse(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uris": redirect_uris,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
            },
            status_code=201,
        )

    async def oauth_authorize(request: Request):
        params = dict(request.query_params)
        if request.method == "POST":
            form = await request.form()
            password = str(form.get("password", ""))
            client_id = str(form.get("client_id", ""))
            redirect_uri = str(form.get("redirect_uri", ""))
            state = str(form.get("state", ""))
            code_challenge = str(form.get("code_challenge", ""))

            if not cfg.admin_password or not secrets.compare_digest(password, cfg.admin_password):
                return HTMLResponse("<h3>管理员密码错误，请返回重试。</h3>", status_code=403)

            code = secrets.token_urlsafe(24)
            with store.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO oauth_codes (code, client_id, redirect_uri, code_challenge, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (code, client_id, redirect_uri, code_challenge, time.time() + 300),
                )
            sep = "&" if "?" in redirect_uri else "?"
            qs = urlencode({"code": code, **({"state": state} if state else {})})
            return RedirectResponse(f"{redirect_uri}{sep}{qs}", status_code=302)

        client_id = params.get("client_id", "")
        redirect_uri = params.get("redirect_uri", "")
        state = params.get("state", "")
        code_challenge = params.get("code_challenge", "")
        with store.connect() as conn:
            row = conn.execute("SELECT redirect_uris FROM oauth_clients WHERE client_id = ?", (client_id,)).fetchone()
            if not row and redirect_uri.startswith("https://") and ".google.com/" in redirect_uri:
                conn.execute(
                    "INSERT OR IGNORE INTO oauth_clients (client_id, client_secret, redirect_uris, created_at) VALUES (?, '', ?, ?)",
                    (client_id, json.dumps([redirect_uri]), time.time()),
                )
                row = {"redirect_uris": json.dumps([redirect_uri])}
        if not row:
            return HTMLResponse("<h3>未知的 OAuth client_id</h3>", status_code=400)
        allowed_uris = json.loads(row["redirect_uris"])
        if "*" not in allowed_uris and redirect_uri not in allowed_uris:
            return HTMLResponse("<h3>redirect_uri 未在白名单内</h3>", status_code=400)

        page = f"""
        <!doctype html>
        <html lang="zh-CN"><head><meta charset="utf-8"><title>授权 Gemini 连接 MCP</title></head>
        <body style="font-family:sans-serif;max-width:420px;margin:60px auto;padding:20px;">
          <h2>授权接入 PipelineSupervisorMCP v{__version__}</h2>
          <p>客户端 ID: <code>{html.escape(client_id)}</code></p>
          <form method="post">
            <input type="hidden" name="client_id" value="{html.escape(client_id)}"/>
            <input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}"/>
            <input type="hidden" name="state" value="{html.escape(state)}"/>
            <input type="hidden" name="code_challenge" value="{html.escape(code_challenge)}"/>
            <label>输入你的 ADMIN_PASSWORD 确认授权：</label><br/>
            <input type="password" name="password" required style="width:100%;padding:8px;margin:10px 0;"/>
            <button type="submit" style="padding:10px 18px;">同意并授权</button>
          </form>
        </body></html>
        """
        return HTMLResponse(page)

    async def oauth_token(request: Request) -> JSONResponse:
        form = await request.form()
        grant_type = str(form.get("grant_type", ""))
        ttl = cfg.oauth_access_token_ttl

        if grant_type == "authorization_code":
            code = str(form.get("code", ""))
            code_verifier = str(form.get("code_verifier", ""))
            redirect_uri = str(form.get("redirect_uri", ""))

            with store.connect() as conn:
                row = conn.execute("SELECT * FROM oauth_codes WHERE code = ?", (code,)).fetchone()
                if not row or row["expires_at"] < time.time():
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                if row["redirect_uri"] != redirect_uri:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                if row["code_challenge"] and not verify_pkce_s256(code_verifier, row["code_challenge"]):
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)

                conn.execute("DELETE FROM oauth_codes WHERE code = ?", (code,))
                access_token = secrets.token_urlsafe(32)
                refresh_token = secrets.token_urlsafe(32)
                conn.execute(
                    """
                    INSERT INTO oauth_tokens (access_token, refresh_token, client_id, expires_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (access_token, refresh_token, row["client_id"], time.time() + ttl),
                )

            return JSONResponse(
                {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "token_type": "Bearer",
                    "expires_in": ttl,
                }
            )

        if grant_type == "refresh_token":
            rt = str(form.get("refresh_token", ""))
            with store.connect() as conn:
                row = conn.execute("SELECT * FROM oauth_tokens WHERE refresh_token = ?", (rt,)).fetchone()
                if not row:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                new_access = secrets.token_urlsafe(32)
                conn.execute(
                    "UPDATE oauth_tokens SET access_token = ?, expires_at = ? WHERE refresh_token = ?",
                    (new_access, time.time() + ttl, rt),
                )
            return JSONResponse(
                {
                    "access_token": new_access,
                    "refresh_token": rt,
                    "token_type": "Bearer",
                    "expires_in": ttl,
                }
            )

        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    # ===== AGY / 本地发包 HTTP 接口 =====
    def _check_agy_key(request: Request) -> bool:
        key = request.headers.get("X-AGY-Key", "")
        return bool(cfg.agy_ingest_key) and secrets.compare_digest(key, cfg.agy_ingest_key)

    async def agy_create_job(request: Request) -> JSONResponse:
        if not _check_agy_key(request):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        body = await request.json()
        job_id = str(body.get("job_id") or f"job_{int(time.time())}_{secrets.token_hex(3)}")
        title = str(body.get("title") or job_id)
        payload = body.get("payload") or {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "payload 必须为 JSON 对象"}, status_code=400)
        res = store.upsert_job(
            job_id=job_id,
            title=title,
            payload=payload,
            job_type=str(body.get("job_type") or payload.get("job_type") or "generic"),
            work_dir=str(body.get("work_dir") or payload.get("work_dir") or ""),
            episode_dir=str(body.get("episode_dir") or payload.get("episode_dir") or ""),
            review_mode=str(body.get("review_mode") or payload.get("review_mode") or cfg.default_review_mode),
            require_review_gate=bool(body.get("require_review_gate", payload.get("require_review_gate", False))),
            max_retries=int(body.get("max_retries", cfg.max_auto_retries)),
            stage=str(body.get("stage") or "PENDING"),
        )
        return JSONResponse(res, status_code=201)

    async def agy_list_jobs(request: Request) -> JSONResponse:
        if not _check_agy_key(request):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        include_closed = request.query_params.get("include_closed", "0").lower() in {"1", "true", "yes"}
        job_type = request.query_params.get("job_type", "").strip() or None
        limit = int(request.query_params.get("limit", "20"))
        jobs = store.list_jobs(include_closed=include_closed, job_type=job_type, limit=limit)
        return JSONResponse({"count": len(jobs), "jobs": jobs})

    async def agy_get_job(request: Request) -> JSONResponse:
        if not _check_agy_key(request):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        job_id = request.path_params["job_id"]
        job = store.get_job(job_id)
        if not job:
            return JSONResponse({"error": f"任务不存在: {job_id}"}, status_code=404)
        return JSONResponse(job)

    async def agy_heartbeat(request: Request) -> JSONResponse:
        if not _check_agy_key(request):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        job_id = request.path_params["job_id"]
        body = await request.json() if await request.body() else {}
        res = store.record_heartbeat(
            job_id,
            summary=body.get("summary"),
            stage=body.get("stage"),
        )
        status_code = 404 if "error" in res else 200
        return JSONResponse(res, status_code=status_code)

    async def health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": "PipelineSupervisorMCP",
                "version": __version__,
                "direct_web_dispatch": True,
                "gpt_primary": cfg.default_gpt_model,
                "gpt_backup": cfg.default_secondary_api_model,
                "local_steps_count": len(LOCAL_STEP_REGISTRY),
                "web_vision_capability": store.get_meta("web_vision_capability", "unknown"),
            }
        )

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with mcp.session_manager.run():
            yield

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", oauth_protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", oauth_authorization_server, methods=["GET"]),
        Route("/oauth/register", oauth_register, methods=["POST"]),
        Route("/oauth/authorize", oauth_authorize, methods=["GET", "POST"]),
        Route("/oauth/token", oauth_token, methods=["POST"]),
        Route("/api/jobs", agy_create_job, methods=["POST"]),
        Route("/api/jobs", agy_list_jobs, methods=["GET"]),
        Route("/api/jobs/{job_id}", agy_get_job, methods=["GET"]),
        Route("/api/jobs/{job_id}/heartbeat", agy_heartbeat, methods=["POST"]),
        Mount("/", app=mcp_app),
    ]
    starlette_app = Starlette(routes=routes, lifespan=lifespan)
    return PureASGIOAuthGate(starlette_app, store, cfg.public_base_url)


def main() -> None:
    cfg = SupervisorConfig.from_env()
    if not cfg.admin_password or not cfg.agy_ingest_key:
        print("[警告] 请务必设置 ADMIN_PASSWORD 和 AGY_INGEST_KEY 环境变量！")
    print(f"[SupervisorMCP v{__version__}] DB={cfg.db_path} | WS={cfg.workspace_root} | Listen={cfg.listen_host}:{cfg.listen_port}")
    uvicorn.run(build_app(cfg), host=cfg.listen_host, port=cfg.listen_port)


if __name__ == "__main__":
    main()
