"""跨项目通用的声学、时间拉伸、算力与交付硬红线常量（零特定剧集硬编码）。"""

from __future__ import annotations

# 统一音频交付格式锁（48 kHz / 24-bit PCM）
TARGET_SAMPLE_RATE: int = 48000
TARGET_SUBTYPE: str = "PCM_24"
TARGET_BIT_DEPTH: int = 24
DEFAULT_FPS: int = 24

# 绝对零拉伸硬锁（ADR-0011）
LOCKED_TIME_STRETCH_RATIO: float = 1.0
MAX_VISIBLE_WINDOW_OVERFLOW_FRAMES: float = 2.0
FADE_MIN_MS: float = 15.0
FADE_MAX_MS: float = 25.0
DEFAULT_FADE_MS: float = 15.0
MIN_PRE_ONSET_GUARD_MS: float = 40.0
MIN_POST_TAIL_GUARD_MS: float = 65.0
DEFAULT_ROOM_TONE_FLOOR_DBFS: float = -56.0
MIN_ROOM_TONE_FLOOR_DBFS: float = -62.0
MAX_ROOM_TONE_FLOOR_DBFS: float = -42.0

# 干净 DSP 默认参数（60Hz HPF + 边缘保护静音门）
DEFAULT_HPF_HZ: float = 60.0
DEFAULT_PAUSE_GATE_DBFS: float = -46.0

# 原生音轨视觉口型滞后标定默认常数（Google Flow 实测 190ms = 4.5 帧 @ 24fps）
FLOW_NATIVE_AV_LAG_SEC: float = 0.19
DEFAULT_SPEECH_BANDPASS_HZ: tuple[float, float] = (250.0, 3600.0)

# 声线母本与音色锁硬红线
MASTER_MIN_DURATION_SEC: float = 8.0
MASTER_TARGET_MAX_SEC: float = 12.0
CAMPP_SAME_SPEAKER_MIN_SIM: float = 0.80
AUDITOR_DEFAULT_CAMPP_FLOOR: float = 0.65
PRESSURE_LAYERS: tuple[str, ...] = ("normal", "low_pressure", "high_effort")
REQUIRED_PRESSURE_ANCHORS: tuple[str, ...] = ("low_pressure", "high_effort")

# 混音与响度门禁
TARGET_LUFS: float = -16.9
LUFS_TOLERANCE: float = 1.0
MAX_TRUE_PEAK_DBTP: float = -1.5
DELIVERY_MAX_TRUE_PEAK_DBTP: float = -1.0
LINEAR_MIX_MAX_RESIDUAL: float = 2.4e-7
OUTSIDE_MIX_EXACT_ZERO_RESIDUAL: float = 0.0

# 客观自然度门禁阈值
AUDITOR_MAX_F0_SPAN_SEMITONES: float = 18.0
AUDITOR_CROSS_SEG_F0_DRIFT_MAX_SEMITONES: float = 3.0
AUDITOR_PROMINENCE_DELTA_MIN: float = 0.08
AUDITOR_MAX_EDGE_STEP_LINEAR: float = 0.005
AUDITOR_TOP_K: int = 3

# 解法 1（同镜连句合并 + 2–3s 前缀续写 + 同场连贯门禁）与解法 4（>0.75s 长停顿 L-Cut/反打藏口型）
SHOT_GROUP_MAX_SINGLE_PASS_SEC: float = 12.0
PREFIX_CONTINUATION_TAIL_MIN_SEC: float = 2.0
PREFIX_CONTINUATION_TAIL_MAX_SEC: float = 3.0
CONTINUITY_MAX_F0_DELTA_SEMITONES: float = 1.5
CONTINUITY_MAX_F0_DELTA_HZ: float = 15.0
CONTINUITY_MAX_LUFS_DELTA_DB: float = 0.5
MAX_NATURAL_INTER_CLAUSE_SILENCE_SEC: float = 0.65
CUTAWAY_TRIGGER_SILENCE_SEC: float = 0.75
DEFAULT_NATURAL_BREATH_PAUSE_SEC: float = 0.55
BILABIAL_CUTBACK_LEAD_FRAMES: int = 3
CUTAWAY_AVOID_REPEAT_WINDOW_SEC: float = 10.0

# 算力与引擎安全红线（受 ADR-0011 锁定）
DEFAULT_COMPUTE_BACKEND: str = "colab"
ALLOWED_COMPUTE_BACKENDS: frozenset[str] = frozenset({"colab", "local-gpu"})
EXPLICIT_LOCAL_GPU_MODEL_WHITELIST: frozenset[str] = frozenset({"voxcpm2", "VoxCPM 2"})
FORBID_SILENT_LOCAL_FALLBACK: bool = True

# 禁止进入生产链的模型与拉伸手段
BANNED_PRODUCTION_ENGINES: frozenset[str] = frozenset({"omnivoice", "flow_music"})
BANNED_TIME_STRETCH_TOOLS: frozenset[str] = frozenset(
    {"wsola", "td_psola", "psola", "rubberband", "atempo", "time_stretch"}
)

# 历史名称别名归一化映射（防同引擎不同标签误报切换）
ENGINE_ALIAS_MAP: dict[str, str] = {
    "arm0_baseline_v19": "v19_locked",
    "v19_original": "v19_locked",
    "arm1_indextts25_legacy": "indextts25",
    "indextts25_legacy": "indextts25",
    "index_tts_25": "indextts25",
    "IndexTTS-2.5": "indextts25",
    "voxcpm_2": "voxcpm2",
    "VoxCPM 2": "voxcpm2",
    "fish_audio_s2_pro": "fish_s2_pro",
    "Fish Audio S2 Pro": "fish_s2_pro",
}

# 跨项目上游模式
VALID_SOURCE_MODES: frozenset[str] = frozenset({"standalone", "remake_v4", "translate"})
VALID_REMAKE_VOICE_MODES: frozenset[str] = frozenset({"decoupled", "legacy"})
DEFAULT_REMAKE_VOICE_MODE: str = "decoupled"
