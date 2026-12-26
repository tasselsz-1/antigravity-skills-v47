"""ADR-0011 算力守卫：默认 Colab 强释卡 + 严禁静默降级本地 + 显式白名单 local-gpu 放行。"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.constants import (
    ALLOWED_COMPUTE_BACKENDS,
    BANNED_PRODUCTION_ENGINES,
    DEFAULT_COMPUTE_BACKEND,
    EXPLICIT_LOCAL_GPU_MODEL_WHITELIST,
)
from ..core.project_profile import normalize_engine_name


class ComputePolicyViolationError(RuntimeError):
    """违反 ADR-0011 算力或模型白名单红线时抛出（原地停机，绝不静默降级）。"""


@dataclass(frozen=True)
class ComputeDecision:
    backend: str
    engine: str
    gpu_tier: str
    requires_colab_release: bool
    approved_by_adr: str = "ADR-0011"


def resolve_compute_backend(
    engine: str,
    compute_backend: str = DEFAULT_COMPUTE_BACKEND,
    explicit_local_gpu_approved: bool = False,
    colab_gpu_tier: str = "L4",
    cloud_failed: bool = False,
) -> ComputeDecision:
    """严格按 ADR-0011 裁决单次合成任务的算力后端。"""
    norm_eng = normalize_engine_name(engine)
    if norm_eng in BANNED_PRODUCTION_ENGINES:
        raise ComputePolicyViolationError(f"禁用生产引擎被拦截: {engine}")

    if cloud_failed:
        raise ComputePolicyViolationError(
            "Colab 云端任务失败：按 ADR-0011 严禁静默降级至本地 GPU，请原地保留现场并上报。"
        )

    backend = str(compute_backend or DEFAULT_COMPUTE_BACKEND).strip().lower()
    if backend not in ALLOWED_COMPUTE_BACKENDS:
        raise ComputePolicyViolationError(f"不支持的算力后端: {backend}")

    if backend == "local-gpu":
        if not explicit_local_gpu_approved:
            raise ComputePolicyViolationError(
                "未获得用户显式授权（explicit_local_gpu_approved=False），按 ADR-0011 禁止调用本地 GPU。"
            )
        whitelist = {normalize_engine_name(x) for x in EXPLICIT_LOCAL_GPU_MODEL_WHITELIST}
        if norm_eng not in whitelist:
            raise ComputePolicyViolationError(
                f"引擎 '{engine}' ({norm_eng}) 不在本地 GPU 48kHz 白名单 {sorted(whitelist)} 内，必须走 Colab 云端。"
            )
        return ComputeDecision(
            backend="local-gpu",
            engine=norm_eng,
            gpu_tier="local-rtx",
            requires_colab_release=False,
        )

    return ComputeDecision(
        backend="colab",
        engine=norm_eng,
        gpu_tier=colab_gpu_tier,
        requires_colab_release=True,
    )


def build_colab_release_wrapper(remote_command: str, gpu_tier: str = "L4") -> str:
    """生成带 try/finally 强释卡与凭据清理的 Colab PowerShell 调度模板（ADR-0011 硬红线）。"""
    return (
        f"# ADR-0011 Colab 强释卡调度模板 (GPU={gpu_tier})\n"
        "try {\n"
        f"    {remote_command}\n"
        "} finally {\n"
        "    # 强制清理凭据并停止全部 Colab 运行时，核验 Active assignments: 0\n"
        '    colab exec -- "rm -f /tmp/rclone.conf"\n'
        "    colab stop --all\n"
        "    colab status\n"
        "}\n"
    )
