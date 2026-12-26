---
name: colab-video-translate
description: "零SSH Colab视频翻译与音视频处理（Demucs分离、转写、翻译配音、本地混音）。触发：「翻译Skill」「视频翻译」「视频译制」「外语视频翻译」「译制配音」「人声分离」「伴奏分离」「Demucs分离」「Colab转写」「提取字幕」「批量朗读」「音视频混音封装」「colab-video-translate」「colab-av」。"
---

# 视频翻译与零 SSH 音视频处理 Skill（`colab-video-translate`）

> 底层工具：`<PROJECTS_ROOT>\tools\colab-av-pipeline`（全局命令 `colab-av`，通过 `uv tool install --editable` 安装，纯 CLI 无可视化）。
> 认证方式：**零额外 GCP 项目**，直接读取并自动刷新本机系统凭据管理器中 `google-colab-cli` 的 OAuth 令牌（未登录先跑一次 `colab login`）。
> 职责边界：专注 **外语视频翻译/译制、Demucs 人声与伴奏分离、faster-whisper 去噪转写、以及纯本地零 GPU 混音封装**；需要 1.0x 零拉伸影视级角色配音与视觉口型对齐时，经 `tools/dubbing_studio/adapters/translate_adapter.py` 无缝交棒 [`voice-dubbing-studio`](../voice-dubbing-studio/SKILL.md)。

---

## 0. 开工前必查与防扣费铁律
<!-- anchor: redlines -->

1. **先体检再开卡**：执行任何云端任务前，先跑 `colab-av --json doctor` 确认 `token_valid`、`ccu_balance`、`eligible_gpus` 与 `active_runtimes`。
2. **默认用完即释放**：云端命令默认在 `finally` 块自动释放本次新申请的 Colab 运行时；多步复用时对首个任务加 `--keep-alive` 记下 `endpoint`，后续传 `--endpoint <ep>`，**结束后必须执行 `colab-av stop --all` 核验归零**。
3. **选卡红线**：
   - `separate` / `transcribe` / `Kokoro`：`--gpu T4` 性价比最高。
   - 译制声音克隆（`--voice-mode clone` / `--engine voxcpm`）：加载需 ≥20 GB 系统内存，**禁用普通 T4（12.7 GB RAM）**，必须用 **`--gpu L4`**（推荐）或 `--gpu T4 --highmem` / `--gpu A100`。
   - **默认禁走本地 GPU 声音复刻**：声音克隆/译制配音仅在 Colab 云端 GPU 执行；因本地声音复刻模型精度不足，未获用户当轮明确要求「用本地」前，严禁私自改跑本机 GPU 本地模型替代或兜底。
   - `mix`：**100% 本地 `ffmpeg` 零 GPU 消耗**。
4. **密钥不落盘**：`HF_TOKEN`、`OPENAI_API_KEY` 仅经环境变量或内存注入远端进程，绝不写入磁盘脚本。
5. **字幕绝对零标点红线（极致版）**：所有导出的 `.srt`/`.vtt` 字幕文件（含双语字幕与软封装字幕）强制执行极致零标点清洗（删除全部中英文标点、小数点与英文撇号，仅留文字/数字与词句间单空格）；`dub_segments.json` 与 `.txt` 保留标点供 TTS 译制配音停顿与语气控制。

---

## 1. 核心能力与标准命令（`--json` 放子命令前）

### 1.1 体检与会话回收（零 CU 消耗）
```powershell
colab-av --json doctor
colab-av --json sessions
colab-av stop <endpoint>
colab-av stop --all
```

### 1.2 视频翻译 / 译制全流水线（核心能力，推荐两段式校对）
<!-- anchor: translate_pipeline -->
链路：`Demucs 人声伴奏分离 → faster-whisper 转写 → 翻译（云端 Qwen3 或外部 OpenAI 兼容 API）→ 落盘 dub_segments.json 暂停校对 → 译制配音（Kokoro 预置 / VoxCPM2 克隆原声）→ 超长自动缩句/≤1.35× 变速对齐 → 混回原背景音（amix normalize=0 + alimiter=0.97）→ -c:v copy 无损封装`。

```powershell
# 第一段：分离 + 转写 + 翻译后落盘待校对字幕并暂停
colab-av --json dub "<外语视频.mp4>" -o "<输出目录>" --src-lang en --tgt-lang zh --translator runtime --review-only --gpu L4

# （人工或 Agent 审核修改 <输出目录>/<stem>.dub_segments.json 中的译文 text）

# 第二段：从校对文件恢复，直接进入译制配音、时长对齐与混音封装
colab-av --json dub "<外语视频.mp4>" -o "<输出目录>" --tgt-lang zh --voice-mode clone --resume "<输出目录>/<stem>.dub_segments.json" --gpu L4
```
- 外部 OpenAI 兼容翻译 API（免拉云端 Qwen3）：`--translator api --api-base "<URL>" --api-key "<KEY>" --api-model "<MODEL>"`（或环境变量 `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL`）。
- 复刻 SOP 挂载验收产物：完成后在 `分集/{ep}/translate/` 产出 `translate_manifest.json`（含输入/输出路径、语言对与产物列表）。

### 1.3 人声与伴奏分离（Demucs `htdemucs`，可独立复用）
```powershell
colab-av --json separate "<输入音视频>" -o "<输出目录>" --gpu T4
# 输出：<stem>.vocals.wav + <stem>.accompaniment.wav（44.1kHz 立体声 PCM_16）
```

### 1.4 智能断句转写（`faster-whisper` + CUDA 自愈 + 8s 词级断句 + SRT/VTT 极致零标点）
```powershell
# 标准转写
colab-av --json transcribe "<输入音视频>" -o "<输出目录>" --language auto --formats srt,txt,json --gpu T4

# 嘈杂原片：先 Demucs 分离干净人声再转写
colab-av --json transcribe "<输入音视频>" -o "<输出目录>" --separate-first --language auto --formats srt,txt,json --gpu T4
```

### 1.5 批量朗读 / 轻量克隆（`tts`）
```powershell
colab-av --json tts "<台词.txt>" -o "<输出目录>" --engine kokoro --lang zh --voice zf_xiaobei --merge --gpu T4
colab-av --json tts "<台词.txt>" -o "<输出目录>" --engine voxcpm --lang zh --ref-audio "<干净人声.wav>" --merge --gpu L4
```

### 1.6 纯本地零 GPU 混音与无损封装（衔接 `flow-music-bgm` 与达芬奇）
```powershell
colab-av --json mix --video "<视频.mp4>" --vocals "<人声.wav>" --bgm "<配乐.wav>" --bgm-volume 0.35 --subtitle "<字幕.srt>" --save-wav "<混音母带.wav>" -o "<成片.mp4>"
```

---

## 2. 零 SSH 基础设施与 SOP 复用说明
<!-- anchor: zero_ssh_infra -->

- 本 Skill 底层基于 `<PROJECTS_ROOT>\tools\colab-av-pipeline` 提供的零 SSH 通信层（`colab_av.control_plane` + `colab_av.jupyter` + `colab_av.files`）：直接复用本机 `google-colab-cli` 钥匙串令牌、官方代理 Jupyter REST/WSS、隐蔽 404 续期、WS 断线 8 次重连与 16MB 分片上传 / `Range` 断点续传下载，无需配置 SSH 密钥或 ngrok。
- 与复刻 SOP 衔接：可随时为原片扒干净伴奏/人声（`separate`）、嘈杂原片高精度提取字幕（`transcribe --separate-first`）、整片外语译制（`dub`），以及把 `flow-music-bgm` 生成的 48kHz 配乐与人声在本地零 GPU 无损混音（`mix`）。
