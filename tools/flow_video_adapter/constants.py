"""Google Flow Omni 1.2 Flash 适配层核心常量与确定性计费/红线校验（对齐格式卡 V1.2）。"""
from __future__ import annotations

from pathlib import Path

FORMAT_CARD_VERSION = "V1.2"
CONTRACT_PATH = "governance/contracts/flow-video.yaml"

# Google Flow Omni 1.2 Flash 阶梯计费（实测锁定）
OMNI_DISCOUNT_MAX_SEC = 10
OMNI_HARD_MAX_SEC = 15
OMNI_BASE_RATE_PER_SEC = 3.0       # 1-10s: 3 credits/sec + 0 credit 1080p upscale
OMNI_PREMIUM_RATE_PER_SEC = 6.0    # 11-15s excess: 6 credits/sec
OMNI_UPSCALE_OVER10_PER_SEC = 1.0  # >10s 1080p upscale: +1 credit/sec over 10s

# 参考图双端通吃红线（Flow 7 图 / Gemini API 6 图，统一锁 <= 6 张纯彩图）
MAX_PURE_COLOR_REFS = 6

# 账号分工硬锁（对齐 MEM-0021）
ALLOWED_VIDEO_PROFILES = ("account_1", "account_2")
FORBIDDEN_VIDEO_PROFILES = ("account_3",)

# 严禁喂给 Omni 的纯灰四宫格故事板特征（排除 storyboards/_refs/ 下的纯彩人物/场景局部参考图）
STORYBOARD_FILENAME_MARKERS = (
    "故事板_",
    "storyboard_",
    "故事板预览",
)
STORYBOARD_SAFE_SUBDIRS = (
    "storyboards/_refs/",
    "storyboards/_work/",
)

# 易诱发 Omni 误判连贯或生成亚空间的提示词风险信号
AMBIGUOUS_CONTINUITY_MARKERS = (
    "同机位",
    "same camera",
    "full spatial continuity",
)

SUBSPACE_TRACKING_MARKERS = (
    "动态跟随中近景",
    "紧跟特写",
    "tracking close-up",
    "tight tracking",
)

STRONG_CONTINUITY_MARKERS = (
    "同机位",
    "同一客厅",
    "同一镜头",
    "同场景",
    "紧接",
    "连贯",
    "连续",
    "保持静止",
    "锁死静帧",
    "三卡",
)

HARD_CUT_MARKERS = (
    "反打",
    "切至",
    "切入",
    "切到",
    "硬切",
    "特写",
    "大近景",
    "全景",
    "大远景",
    "玄关",
    "垃圾桶",
    "微观",
)


def estimate_omni_credits(duration_sec: float, *, include_upscale_1080p: bool = False) -> float:
    """按 Flow Omni 1.2 Flash 实测阶梯计费计算积分（1-10s=3/s+免费1080p，11-15s超出段=6/s+1/s超分）。"""
    sec = float(duration_sec)
    if sec <= 0:
        raise ValueError(f"duration_sec 必须 > 0，收到: {duration_sec}")
    if sec > OMNI_HARD_MAX_SEC:
        raise ValueError(f"单段时长 {sec}s 超过 Flow Omni 硬上限 {OMNI_HARD_MAX_SEC}s")
    if sec <= OMNI_DISCOUNT_MAX_SEC:
        return round(sec * OMNI_BASE_RATE_PER_SEC, 2)
    excess = sec - OMNI_DISCOUNT_MAX_SEC
    gen_cost = OMNI_DISCOUNT_MAX_SEC * OMNI_BASE_RATE_PER_SEC + excess * OMNI_PREMIUM_RATE_PER_SEC
    upscale_cost = excess * OMNI_UPSCALE_OVER10_PER_SEC if include_upscale_1080p else 0.0
    return round(gen_cost + upscale_cost, 2)


def is_grayscale_storyboard_path(path_or_ref: str | Path) -> bool:
    """判定引用路径是否为黑白/纯灰宫格故事板（排除 storyboards/_refs/ 彩图参考）。"""
    norm = str(path_or_ref).strip().replace("\\", "/").lower()
    if any(safe in norm for safe in STORYBOARD_SAFE_SUBDIRS):
        return False
    fname = Path(norm).name
    return any(marker.lower() in fname for marker in STORYBOARD_FILENAME_MARKERS)


def validate_video_profile(profile: str) -> str:
    """校验 Flow 生视频账号合法性（MEM-0021：严禁使用 3 号 account_3 生视频）。"""
    clean = str(profile or "").strip()
    if not clean:
        raise ValueError("必须指定 Flow 视频账号 profile（1 号 account_1 或 2 号 account_2）")
    if clean.lower() in {p.lower() for p in FORBIDDEN_VIDEO_PROFILES}:
        raise ValueError(
            f"禁止使用 {clean} 生视频（MEM-0021 红线：3 号仅用于 0 积分生图；生视频仅限 {', '.join(ALLOWED_VIDEO_PROFILES)}）"
        )
    return clean
