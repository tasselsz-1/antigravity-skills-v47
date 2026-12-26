# 第四棒状态路由详表与四档生产矩阵细则（迁自 video-recreation-p4/SKILL.md）

> 本文件逐字保留原 ideo-recreation-p4/SKILL.md 的完整状态衔接表与四档生产矩阵详表，供外协方/GPT 通道按需引用；AGY 路由层只读派单卡 SKILL.md。

| 当前状态 / 用户口令 | 唯一必读子卡（严禁一次全读） | 衔接断点 |
| :--- | :--- | :--- |
| **`WAIT_HUMAN_VIDEO_DROP`**（简写 P4-0 · Veo/Omni 生视频等视频入库）<br/>`<原始生成视频/>` 未齐备 / “P4-0” / “第四棒生视频” / “Veo/Omni生视频” / “Flow生视频” | [`flow-video-runner`](../../flow-video-runner/SKILL.md) | P2 图资 + `--flow-only` 总表即可先跑 720p 落盘至 `原始生成视频/`（人物细节动作/具名主角/开口走 `Omni Flash 1.2` 原生直出，`Veo 3.1 Lite` 仅纯空镜及极简走过/背影穿过/远景剪影；冷却窗在 Colab 并行跑 P3 心声/配乐）；先过 `build-proxy-fcpxml` 720p 定稿，再对定稿段 0 积分下载原生 `1080p`（即梦段待 `check-delivery` 通过后人工或 `libtv-video-runner` 补齐） |
| **`P4A_COLAB_VSR_AND_FCPXML`**（简写 P4A） / “第四棒” / “第四棒A” / “720p代理” | [`references/p4a-colab-vsr-fcpxml.md`](./p4a-colab-vsr-fcpxml.md) | 三段式：`build-proxy-fcpxml` 720p 验片定稿 → 定稿段 1K 替换（`SKIP_FLOW_OMNI_NATIVE` / `SKIP_JIMENG_NATIVE` 100% 原生音画直通）+ `<1080p` 缺口兜底超分 + 按需纯音频换音色 VC（彻底停用 `LatentSync` 等对口型模型）→ 达芬奇 **Relink** 无痛升格或正式 `build-fcpxml` 进 **人工断点 ②** |
| **`P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE`**（简写 P4B） / “第四棒B” / “成片终检” / “封板” | [`references/p4b-master-verify-seal.md`](./p4b-master-verify-seal.md) | 两步封板：`phase4-verify-master` → 人工回看 → `phase4-confirm-master` → `ALL_DONE` |
| **按需备选**：仅用户明确指定 `--target-fps 60` / “60帧高刷” | [`references/optional-60fps-hfr-sop.md`](./optional-60fps-hfr-sop.md) | 常规默认 `24fps` **严禁读取**（0 Token） |

## 二、第四棒四档生产矩阵速查（`--p4-profile` + `--aspect-ratio 16:9|9:16` · 全档默认锁 `24fps`）

> **默认档位与画幅自动路由**：全链路画幅默认 `16:9` 横屏（竖屏项目随 `init --aspect-ratio 9:16` 全自动切换）；未显式传 `--p4-profile` 时**默认交付 `1K @ 24fps`**，按第一棒 `style_and_cast.json` 画风自动路由为 **`anime_1k`** 或 **`live_1k`**；**仅用户明确提出 `4K` 需求时**显式启用 `--p4-profile anime_4k`（或预留 `live_4k`）。未显式传 `--target-fps` 时一律硬锁 `24fps`（残留 `target_fps=60` 自动告警覆盖为 `24`）。

| 生产档位 | CLI 参数与规格（`16:9` / `9:16`） | 核心处理路径 | 目录 / FCPXML 格式 / 成片命名 |
| :--- | :--- | :--- | :--- |
| **`动漫 1K`** | `--p4-profile anime_1k`<br/>`1920×1080` / `1080×1920` @ `24fps` | 动漫主力档；Flow/Omni 原生 `1080p @ 24fps` 定稿段（`SKIP_FLOW_OMNI_NATIVE` / `SKIP_JIMENG_NATIVE` 100% 原生音画）**默认直通封装**；`<1080p` 缺口段走 `realesr-animevideov3.pth` 单步 `antialias` 兜底至 `1K`（仅显式设 `FORCE_ANIME_VSR=1` 才重跑）；彻底停用 `LatentSync` 等对口型模型，跨段音色不齐按需走纯音频换音色 VC | `已超分1K_24fps/` · `FFVideoFormat1920x1080p24` / `1080x1920p24` · `第NN集_1K24fps_成片.mp4` |
| **`动漫 4K`** ⭐ | `--p4-profile anime_4k`<br/>`3840×2160` / `2160×3840` @ `24fps` | 精品大屏档（默认不启，仅用户明确指定）；`realesr-animevideov3.pth` + GPU FP32 `bicubic(antialias=True)` 单步直出 `4K` | `已超分4K_24fps/` · `FFVideoFormat3840x2160p24` / `2160x3840p24` · `第NN集_4K24fps_成片.mp4` |
| **`真人 1K`** | `--p4-profile live_1k`<br/>`1920×1080` / `1080×1920` @ `24fps` | 真人主力档；Flow/Omni 原生 `1080p @ 24fps` 定稿段（`SKIP_FLOW_OMNI_NATIVE` / `SKIP_JIMENG_NATIVE` 100% 原生音画）**默认直通封装**（彻底停用 `LatentSync` 等对口型模型；跨段音色不齐按需走纯音频 VC：分离原生人声 → 按角色声线母本 1:1 帧同步转换 → 混回原生 SFX，零改画面）；`<1080p` 非原生 1K 缺口段走 `RealESRGAN_x2plus.pth` 兜底至 `1K` | `已超分1K_24fps/` · `FFVideoFormat1920x1080p24` / `1080x1920p24` · `第NN集_1K24fps_成片.mp4` |
| **`真人 4K`** ⚠️ | `--p4-profile live_4k`<br/>`3840×2160` / `2160×3840` @ `24fps` | 工程接口预留（暂不启用）；未来需高码率源 + `RealESRGAN_x2plus.pth` + 低权重 `CodeFormer`/`GFPGAN` | `已超分4K_24fps/` · `FFVideoFormat3840x2160p24` / `2160x3840p24` · `第NN集_4K24fps_成片.mp4` |
