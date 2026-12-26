# 第四棒 A（`P4A`）：720p 代理验片定稿 → 定稿 1K 替换与缺口超分 → 纯音频换音色（VC）→ 达芬奇 Relink 无痛升格

> **触发时机与必读**：Flow 通道片段通过 **`P4-0`（[`flow-video-runner`](../../flow-video-runner/SKILL.md)）** 先出 720p 回盘至 `<在制工作区>/原始生成视频/`（同时趁冷却窗在 Colab 并行推进 P3 音频），严禁一上来全量下载 1K；先跑 `Stage P4-Proxy` 过 720p 代理时间线审片定稿，待定稿 + 第三棒完整 `check-delivery` 全过（含即梦 / [`libtv-video-runner`](../../libtv-video-runner/SKILL.md) 齐备）后再进 `Stage P4-Replace` 与达芬奇交接。Colab 硬件优先 **`--gpu L4`**（按需 `A100`），CLI/SSH 与 `try/finally` 清凭据关机规范详见 [`colab-ssh-rclone`](../../colab-ssh-rclone/SKILL.md)，任务无论成败必须强制 `rm -f /tmp/rclone.conf` + 刷盘 + `runtime.unassign()` / `colab stop` 并核验 `Active assignments: 0`。

---

## Stage P4-Proxy：`build-proxy-fcpxml`（720p 代理时间线验片定稿）
<!-- anchor: p4a_proxy_vsr -->

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py build-proxy-fcpxml --project-root "<项目根目录>" --episode "第01集"
```

1. **物理隔离与占位机制（严禁引用 `原视频段落/`）**：
   - 默认输出至 `<在制工作区/第NN集>/720p代理时间线/`，与正式 P4A 时间线物理隔离；
   - 已拍段挂载 `原始生成视频/` 的 720p MP4（保留完整 Handles 裁切基准），未拍段自动按 `cuts.csv` 逐镜挂 P2 原创首帧 PNG 占位；
   - 自动挂载已有 `48000Hz` 台词（`Lane 1`）与按 Cue 错轨落位（`lane="-1"`/`"-2"`）的 `48000Hz` 配乐（`ACE-Step 1.5` 或 MusicFX），并严格执行 FCPXML 1.9 DTD 嵌套与音频 `ROUND_FLOOR` 整帧防超限。
2. **审片定稿与废片淘汰**：用户导入达芬奇 21 审片，确认动作、节奏与音画可行；**对不满意的废片直接在 720p 阶段用 `flow_runner.py` 重抽或返修**，避免给废片白白浪费 Flow 1K 导出频次与 WAF 额度。

---

## Stage P4-Replace：定稿段 0 积分 1080p 替换 + 缺口 `RealESRGAN` 兜底 + 按需纯音频换音色（VC，彻底停用 `LatentSync`）

> **硬前置**：进入本阶段前，必须确认 ① 720p 代理时间线全部镜头已定稿；② 第三棒已完成完整 `pack-delivery` 与 `check-delivery`（九项静态终检 100% `PASS`）；③ 全部定稿段齐备于 `<在制工作区>/原始生成视频/`。

### 1. 定稿段 Flow 0 积分原生 `1080p` 替换
仅对最终留用的定稿片段执行 `flow_runner.py upscale --scale 1080p --segments <定稿列表> --batch-size 3`（Flow 站内 **0 积分免费**导出原生 `1080×1920` / `1920×1080`，覆盖前自动备份原 720p 至 `原始生成视频_720p备份/`；Ultra 账号先单条验通文案与落盘分辨率再错峰分波）。

### 2. `build-colab`：回盘体检 + Colab 原生 1K 直通 / `<1080p` 缺口超分 / 原生音画透传（硬锁 `24fps`）

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py build-colab --project-root "<项目根目录>" --episode "第01集"
```

1. **硬锁 `24fps` 与视频流独立帧数核验**：
   - 未显式传 `--target-fps` 时一律硬锁 `24fps`（旧任务清单残留 `target_fps=60` 自动告警覆盖为 `24`）；全链路帧率容差 **`23.95–24.05fps`**，免跑 `RIFE` 光流插帧；
   - 按**视频流独立可读帧数与时间戳**核验 `missing_frames == 0`，严防长音轨掩盖短画面。
2. **Colab `.ipynb` 五大硬核标准**：
   1. **直读第三棒 `48000Hz` 心声/旁白 & 彻底停用 `LatentSync`**：所有开口镜头 100% 走 `Omni Flash 1.2` / 即梦 `Seedance 2.0` 原生音画直出，**正式永久停用 `LatentSync 1.6` 等对口型模型**（仅在脚本底层保留历史回归兼容代码且默认 **100% 跳过**；**严禁**克隆 `LatentSync` 仓库、安装其依赖、初始化其权重或走「闭嘴底片 + 对口型」路线）。
   2. **全相对云盘工程路径**：统一基于 `/content/drive/MyDrive/短剧复刻工作站/...` 相对寻址。
   3. **原生 1K 默认直通（100% 透传 `SKIP_FLOW_OMNI_NATIVE` 与 `SKIP_JIMENG_NATIVE` 原生音画）+ `<1080p` 缺口兜底超分 + 纯音频后期换音色（VC）**：
      - Flow（含 **`Omni Flash 1.2` 原生开口 `SKIP_FLOW_OMNI_NATIVE`**）与即梦/LibTV（`SKIP_JIMENG_NATIVE`）原生已达 `1080p @ 24fps` 的定稿片段无论 `live_1k` 还是 `anime_1k` **默认直接直通封装**，`--audio_codec copy` 100% 透传保留原生音画（仅在 Colab 显式设 `FORCE_ANIME_VSR=1` 或任务字段 `force_anime_vsr: true` 时才重跑动漫超分）；
      - **仅对 `<1080p` 的非原生 1K 缺口段**（如无 1080p 选项或第三方 720p 片段）走 `RealESRGAN` 单步超分兜底至 `1K`（同样保留原音画）；
      - **跨段音色不齐纯音频 VC 补齐铁律（零改画面、零毁口型 · 已实装零 SSH 分离与本地混回）**：若原生直出镜头跨段音色不一致，**严禁重绘画面或启用对口型模型**，统一走纯音频换音色（Voice Conversion）：
        1. **零 SSH 人声/环境音分离**：运行 `colab-av --json separate "<segment_XX.mp4>" -o "<vc_dir>" --gpu T4`（Colab T4 Demucs 自动输出 `*.vocals.wav` 干声轨与 `*.accompaniment.wav` 原生 SFX/BGM 伴奏轨并自动关机）；
        2. **1:1 帧同步声线转换**：按第二棒批准的 `48000Hz` 角色声线母本对 `*.vocals.wav` 做 1:1 帧同步声线转换（如 Seed-VC / RVC）；
        3. **纯本地零 GPU 无损混回**：运行 `colab-av --json mix --vocals "<vc_vocals.wav>" --bgm "<*.accompaniment.wav>" --video "<segment_XX.mp4>" -o "<已超分1K_24fps/segment_XX.mp4>"`（内置 `amix=normalize=0,alimiter=limit=0.97` 防削波 + `-c:v copy` 零损画面封装）。
   4. **声画轨分流与单步 GPU `antialias` 缺口兜底超分**：
      - **原生音画透传镜头（`SKIP_FLOW_OMNI_NATIVE` / `SKIP_JIMENG_NATIVE`）**：100% 不动口型，原生 `1080p @ 24fps` 直接直通封装，`--audio_codec copy` 保留原生音画（音色不齐时仅按上述纯音频 VC 流程换音轨，心声另挂 `Lane 2 OS_Track`）；仅 `<1080p` 缺口段单步 `spandrel` FP16 GPU `antialias` 超分。
      - **Step 2 内嵌自举与兜底策略**：开头执行 `ensure_vsr_pipeline_env()` 将内嵌 `vsr_pipeline/batch_processor.py` 写出至 `_runtime_modules/` 并注入 `PYTHONPATH`；严禁两步阶梯超分——原生 `1080p` 在 `1K` 档默认直通，`<1080p` 缺口段动漫用 `realesr-animevideov3.pth`、真人用 `RealESRGAN_x2plus.pth` 单步 GPU `antialias` 定标至 `1K`；显式传 `--target_fps 24` 免跑 RIFE；结束后自动刷盘关机。

---

## Stage P4-Relink & 正式交接：达芬奇 Relink 无痛升格 / `build-fcpxml`（人工断点 ②）

1. **路线 A（推荐 · 达芬奇 Relink 无痛升格）**：若已在 720p 代理时间线完成剪辑、变速、字幕与调色，直接在达芬奇 21 中将项目/时间线分辨率改为 `1080×1920`（横屏 `1920×1080`）`@ 24fps`，执行 **Relink（重新链接媒体）** 将代理片段切换指向 `已超分1K_24fps/` 中的定稿 1K 成片，零返工无痛升格。
2. **路线 B（标准重导 · `build-fcpxml` 零回退 + 累计切点帧号表 + FCPXML 1.9 DTD 实时校验）**：
   ```powershell
   python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py build-fcpxml --project-root "<项目根目录>" --episode "第01集"
   ```
   - **零回退与独立帧数门禁**：**严禁回退引用 `原视频段落/*.mp4`**！仅引用对应 `--p4-profile` 与 `aspect_ratio` 复测达标的 `已超分1K_24fps/*.mp4`（或 `已超分4K_24fps/*.mp4`），要求 `23.95–24.05fps`、`missing_frames == 0` 且视频流时长 `>= cuts.csv` 目标 `real_dur`，缺段缺帧立即非零退出。
   - **累计切点 `24fps` 帧号表与 FCPXML 1.9 DTD 严格合规**：先将累计切点映射为 `24fps` 帧号 `F_i` 再用 `F_i - F_{i-1}` 算段长消除累积漂移；`1K` 用 `FFVideoFormat1920x1080p24`（竖屏 `FFVideoFormat1080x1920p24`），`4K` 用 `FFVideoFormat3840x2160p24`（竖屏 `FFVideoFormat2160x3840p24`），统一 `frameDuration="100/2400s"`；`<asset>` 用子元素 `<media-rep kind="original-media" src="..."/>`（禁 `<asset src="...">`）；音轨 `<asset-clip>` 用 `audioRole`（禁 `role`）；内置 `lxml.etree.DTD` 未过实时校验立即非零退出。
   - **排布预检落盘**：自动写入 `V1`（裁除尾部 Handles 余量）、`Lane 1 (audioRole="dialogue")`、`Lane 2 (audioRole="effects")` 及配乐轨，输出 **《`口型与字幕时间点核验记录.json`》**（仅作时间线排布预检，**严禁代替 P4B 母带实测**）与 **《`时间线与达芬奇交接单.md`》**。

### 人工断点 ②：DaVinci Resolve 21 四项确认与导出
DaVinci Resolve 21 免费版限制控制台 `dofile`/外部脚本，标准交付统一走 GUI（Relink 升格或 **`文件 → 导入 → 时间线… (Ctrl+Shift+I)`** 导入 `.fcpxml`），对照《`时间线与达芬奇交接单.md`》完成 **4 项人工确认** 后导出对应档位母带（`分集/第NN集/第NN集_1K24fps_成片.mp4` 或 `第NN集_4K24fps_成片.mp4`）：
1. **三节点破塑调色树（Color 页面 Timeline 全局节点）**：`Node 1`（曝光/色温一级校色）➔ `Node 2`（`Midtone Detail = +20` 中频破塑消蜡感）➔ `Node 3`（`Kodak 2383` 胶片 LUT）；
2. **`V2` 胶片颗粒层**：挂载 `35mm Film Grain Overlay`（混合模式 `Overlay`）；
3. **切镜处 `0.25s` L-Cut / J-Cut 微调**：抽听对话切镜声音桥过渡；
4. **字幕描边与编码规格**：导入/确认 `第NN集_字幕.srt`，**字幕轨统一开启 `2–3 px` 纯黑描边（Stroke）防亮部吃字**；交付页选 **`H.264 Master`**（格式 `MP4`、网络优化）时**必须显式选择 `High Profile`**（或改用 `H.265 Main10`）渲染导出。

导出完成后汇报并交由 **`P4B`（[`p4b-master-verify-seal.md`](./p4b-master-verify-seal.md)）** 执行两步封板。
