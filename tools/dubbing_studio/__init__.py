"""跨项目影视级零拉伸后期配音引擎（voice-dubbing-studio / tools.dubbing_studio）。

核心硬红线（受 ADR-0011 锁定）：
1. 默认算力后端为 Colab 云端 GPU（强释卡 try/finally），严禁未授权或失败时静默降级本地 GPU；
   仅用户显式传入 --compute local-gpu 时允许白名单原生 48kHz 模型（VoxCPM 2）使用本地 GPU。
2. 绝对 1.0x 零时间拉伸（严禁 WSOLA / TD-PSOLA / Rubberband / atempo）。
3. 单角色单 MASTER + 单引擎零切换（total_voice_switches == 0）。
4. 线性混音守恒（outside_dx_max_residual == 0.0, outside_mix_max_residual == 0.0）与 48kHz/24-bit 交付。
5. 原生音轨视觉口型真值对齐（内置 Google Flow 实测滞后常数 0.19s + 1.0x 谷底分句重锚）。
"""

from __future__ import annotations

__version__ = "2.1.0"
__all__ = ["__version__"]
