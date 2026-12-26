# 开源 TTS 引擎选型矩阵与 Colab H200 工作台速查

> **唯一 Notebook 源码**：[`../resources/colab_h200_voice_dubbing.ipynb`](../resources/colab_h200_voice_dubbing.ipynb)（合并自原 `colab-voice-dubbing`，与 `tools/dubbing_studio/synth/engine_router.py` 保持单一事实源同步）。
> **算力红线（ADR-0011）**：默认统一走 **Google Colab 云端 GPU**（`try/finally` 清 `/tmp/rclone.conf` + `colab stop` 核验 `Active assignments: 0`）；严禁云端失败静默降级本地；仅用户显式传 `--compute local-gpu --approve-local-gpu` 时允许本机 GPU 跑白名单原生 48kHz 模型 `VoxCPM 2`。

## 1. 开源 TTS / VC 选型矩阵

| 定位 | 模型（仓库） | 核心优势 | 默认算力 |
| :--- | :--- | :--- | :--- |
| **原创捏声 / 两跳蒸馏 / 对话主力** | **`VoxCPM 2`**（`openbmb/VoxCPM2`） | Apache 2.0、原生 **48kHz**、无电音、9 种方言、自然语态 | Colab L4（支持显式授权 `--compute local-gpu`） |
| **强情绪戏 / 心声 OS / 控时长** | **`IndexTTS-2.5`**（`IndexTeam/IndexTTS-2.5`） | 音色与情绪解耦、强情绪爆发、时长分布精准 | Colab L4 / H200 |
| **长旁白 / 跨语种高拟人译制** | **`Fish Audio S2 Pro`**（`fishaudio/s2-pro`） | 呼吸感与口语松弛度第一档、80+ 语种（需 `HF_TOKEN`） | Colab H200 |
| **纯音频 1:1 帧同步换音色** | **`Seed-VC`** | 零改画面、保留原表演口型与节奏 | Colab L4 |
| **固定角色少样本微调 / 高吞吐多语种** | **`GPT-SoVITS`** / **`Qwen3-TTS-1.7B`** | 1–5 分钟高保真微调 / 中英混读多语种 | Colab L4 / H200 |

## 2. Colab H200 Notebook 单元索引
<!-- anchor: notebook_cells -->

| Cell | 用途 | 独立环境 / 权重持久化路径 |
| :--- | :--- | :--- |
| **Cell 1** | 挂载 Google Drive、创建 `tts_studio/{models,hf_cache,outputs}`、加载 `HF_TOKEN`、安装 `uv` | 每次重开 Colab 必先跑 |
| **Cell 2** | **`IndexTTS-2.5`** WebUI | `/content/index-tts` ｜ 权重 `Drive/.../models/IndexTTS-2.5` |
| **Cell 3** | **`Fish Audio S2 Pro`** WebUI | `/content/fish-speech`（`/content/envs/fish`）｜ 权重 `Drive/.../models/fish-s2-pro` |
| **Cell 4** | **`VoxCPM 2`** WebUI | `/content/VoxCPM`（`/content/envs/voxcpm`）｜ 缓存 `Drive/.../hf_cache` |
| **备用 Cell** | **`cloudflared`** 公网隧道（端口白屏时在 WebUI 前先跑） | 输出 `https://xxxx.trycloudflare.com` |

## 3. 常见故障速查
<!-- anchor: troubleshooting -->

| 现象 | 原因 | 解决方案 |
| :--- | :--- | :--- |
| 下载 `fishaudio/s2-pro` 报 `401/403` | 未同意 HF Gated 协议或未开 Secrets | 同意协议 → Colab Secrets 填 `HF_TOKEN` 并开启权限 → 重跑 Cell 1 |
| `Address already in use: 7860` | 旧 WebUI 未退出 | 执行 `!fuser -k 7860/tcp \|\| true` 释放端口 |
| `serve_kernel_port_as_window` 白屏 | 浏览器拦截第三方 Cookie | 先跑 **备用 Cell（`cloudflared`）** 再启动 WebUI |
| 重开 Colab 权重重复下载 | `HF_HOME` 未指向 Drive 或空间不足 | 确认已跑 Cell 1 且 Google Drive 剩余空间 ≥ 40GB |
