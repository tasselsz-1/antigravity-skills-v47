---
name: voice-dubbing-studio
description: 跨项目独立影视级零拉伸后期配音引擎（合并原 Colab 声音模仿与 V2.0 零拉伸/单角色锁音色/Flow-190ms 视觉口型对齐/盲听 HTML/DRT 交付）。触发：「精配音」「零拉伸配音」「配音流水线」「声音模仿」「视频配音」「Colab配音」「H200配音」「第一集配音返修」「译制精配音」「口型对齐配音」「voice-dubbing-studio」「启动IndexTTS」「启动Fish Speech」「跑开源TTS」。
---

# 独立影视级后期配音引擎（`voice-dubbing-studio`）

> 代码根目录：[`tools/dubbing_studio/`](../../../tools/dubbing_studio/__init__.py) ｜ 公开契约：[`governance/contracts/voice-dubbing.yaml`](../../../governance/contracts/voice-dubbing.yaml) ｜ 决策锁：**`ADR-0011`**（已合并取代旧 `colab-voice-dubbing`）。
> 适用范围：**独立单集返修**（如《示例历史剧》EP01/EP03+）、**视频复刻主链解耦后期精配**（`remake_v4`）、**外语视频高质量译制精配**（衔接 `colab-video-translate`）。

## 0. 绝对工程红线（ADR-0011）
<!-- anchor: redlines -->

1. **算力默认云端 + 禁静默降级**：默认 `--compute colab`（`try/finally` 强清 `/tmp/rclone.conf` + `colab stop` + `Active assignments: 0`）。云端失败必须原地停机上报，**严禁静默降级本地 GPU**；仅在用户明确要求/显式传入 `--compute local-gpu --approve-local-gpu` 时，允许本机 GPU 跑白名单原生 `48kHz` 模型 **`VoxCPM 2`**（本机 Whisper ASR / CAM++ / 口型对齐 / 混音 / HTML / DRT 不受限）。
2. **绝对 `1.0x` 零时间拉伸**：严禁 `atempo` / `WSOLA` / `TD-PSOLA` / `Rubberband`；语速不合只能换自然原速抽卡或谷底分句重锚。
3. **单角色单 MASTER + 单引擎零切换**：`total_voice_switches == 0`，物理隔离 `voice_cast/`（声线库）与 `acting_guides/`（表演导戏源）。
4. **线性混音守恒与只读保护**：统一 `48000Hz / 24-bit PCM` 四轨（`DX/FX/MX/MIX`），编辑窗外残差必须严格等于 `0.0`，目标 `-16.9 ± 1.0 LUFS`、`True Peak <= -1.0 dBTP`；严禁覆写只读原片或封印声线库。
5. **字幕绝对零标点红线（极致版）**：所有输出 `.srt` / `.ass` 与审片 MP4 烧录字幕强制经 `tools/core/subtitle_contract.py` 执行极致零标点清洗与门禁拦截（连小数点与撇号一律清除，仅留文字/数字与词句间单空格）；配音台词原文保留标点供 TTS 停顿与情绪控制。

## 1. 统一 CLI 快速启动
<!-- anchor: quick_start -->

```powershell
# 1) 环境与 ADR-0011 红线自检
python -B -m tools.dubbing_studio --json doctor

# 2) 按上游模式初始化标准 dubbing_project.json（不污染只读源）
python -B -m tools.dubbing_studio --json init --mode standalone|remake_v4|translate ... --out-profile "<dir>/dubbing_project.json"

# 3) 校验配置、单角色 0 切换与算力合规 + 生成 1.0x 抽卡计划
python -B -m tools.dubbing_studio --json verify --profile "<dir>/dubbing_project.json"
python -B -m tools.dubbing_studio --json plan-synth --profile "<dir>/dubbing_project.json"
```

## 2. 阶段 1–2：母本锻造、音色锁与多引擎零拉伸合成
<!-- anchor: stage_cast_synth -->

- **主母本锻造与连句续写**（`cast/cast_forge.py`, `synth/engine_router.py`）：`8–12s` 原生 `48kHz` 主母本 + 气压锚点；同镜连句合并一次生成，超 `12s` 用上段末 `2–3s` 前缀续写（Prefix Continuation）。
- **引擎选型与 Colab H200 工作台**：详见 [`references/colab-engines-and-notebooks.md`](./references/colab-engines-and-notebooks.md) 与唯一源码 [`resources/colab_h200_voice_dubbing.ipynb`](./resources/colab_h200_voice_dubbing.ipynb)。

## 3. 阶段 3–4：原生音轨视觉口型对齐与三层质检
<!-- anchor: stage_lipsync_qc -->

- **视觉口型真值映射**（`lipsync/`）：从干净分镜视频提取 `250–3600Hz` 原生语音岛，减去实测音画滞后常数（Google Flow 跨镜实测 **`0.19s / 4.5 帧`**）获得真值口型起止，用 `valley_aligner.py` 在谷底 `1.0x` 重锚（禁 `>0.75s` 死静音，超长气口出 L-Cut/反打与 `b/p/m` 闭唇音回切标记）。
- **三层质检**（`qc/`）：`natural_auditor.py` 客观与同场连贯门禁（`|ΔF0|<=±1.5st/±15Hz`、`|ΔLUFS|<=±0.5dB`）→ `gpt_audio_qc.py`（ADR-0010）→ `blind_review_html.py` 零外链单文件盲听 HTML。

---

## 4. 阶段 5：线性混音、DRT/干净 MP4 交付与云盘校验
<!-- anchor: stage_delivery -->

- **四轨线性混音守恒**（`delivery/stem_mixer.py`）：按编辑窗精确合成短 SHA-256 命名的 `DX / FX / MX / MIX` 四轨 `48000Hz / 24-bit PCM`，自动硬核验窗外 `outside_dx_max_residual == 0.0`、`outside_mix_max_residual == 0.0`、`True Peak <= -1.0 dBTP` 与目标 `-16.9 ± 1.0 LUFS`。
- **同步字幕、DRT 与干净审片 MP4**（`delivery/srt_and_drt.py`, `delivery/review_video.py`）：基于视觉口型起止自动生成零重叠且极致零标点 `.srt`、DaVinci Resolve `.drt`（含 ZIP XML 完整性校验），并在零标点 ASS 门禁通过后从干净无字幕分镜原片烧录封装 `AAC 256k 48kHz` 审片 MP4。
- **云盘对账同步**（`delivery/gdrive_sync.py`）：增量镜像至 Google Drive、自动清理旧哈希残余文件，并完成 `100%` SHA-256 逐文件对账；细则见 [`references/lipsync-and-delivery.md`](./references/lipsync-and-delivery.md)。

---

## 5. 三大上游解耦接入速查
<!-- anchor: adapters -->

- **独立返修（`standalone`）**：如《示例历史剧》EP01 返修或外部成片，直接喂入台词 CSV/JSON + 声线库 + 干净分镜目录即可全独立运行。
- **视频复刻解耦（`remake_v4`）**：P3 `check-delivery` 默认 `--voice-mode decoupled` 不再被声线卡死；视频出片后经 `remake_v4_adapter.py` 读取 `cuts.csv` + `台词生成表.csv` 并按 `voice-dubbing.yaml` 回写交付物交接 P4B。
- **外语译制精配（`translate`）**：先由 `colab-video-translate` 完成 Demucs 分离、转写与译文校对，再经 `translate_adapter.py` 消费 `*.dub_segments.json` + `*.accompaniment.wav` 升级为 `1.0x` 影视级译制。
