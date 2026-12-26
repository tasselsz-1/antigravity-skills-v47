# 第三棒执行细则（Colab 台词配乐 / pack-delivery / 九项逐项核验 / LibTV · 迁自 video-recreation-p3/SKILL.md）

> 本文件逐字保留原 ideo-recreation-p3/SKILL.md 的全部四环节执行细则，供外协方/GPT 通道 prompt 引用；AGY 路由层只读派单卡 SKILL.md。

## 环节 1：Colab 零样本克隆全集台词、心声 OS 与可选纯器乐配乐（可趁 Flow 冷却窗并行）

> 纯 Colab 云端计算**绝不触碰本地 Chrome 单飞锁或 Flow 网络**，适合在 `P4-0` Flow 5–8 分钟波间冷却或小时/WAF 冷却窗内并行推进。

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第01集>"
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py build-voice-colab --project-root "<项目根目录>" --episode "第01集" --stage dialogue
```
*（对应 `phase-status` 触发状态：**`P3_DELIVERY_VERIFY`**［简写 P3］；本棒通过 `check-delivery` 签发静态九项核验后，状态推进至 **`WAIT_HUMAN_VIDEO_DROP`**［即 P4-0 等视频入库］→ **`P4A_COLAB_VSR_AND_FCPXML`**［即 P4A］。按需切换引擎/算力：追加 `--tts-engine indextts25|fish_s2_pro|voxcpm2` 与 `--gpu L4|A100|H200`；引擎选型与独立 `uv` / Drive 权重规范唯一事实源见 [`voice-dubbing-studio`](../../voice-dubbing-studio/SKILL.md)）*

1. **引擎自动路由与硬件**：`build-voice-colab --stage dialogue` 默认自动路由 **`indextts25`**（`IndexTeam/IndexTTS-2.5`，情绪解耦与精准卡时长主力，`--gpu L4`）；长旁白/解说切 **`fish_s2_pro`**（`fishaudio/s2-pro`，需 Colab Secrets `HF_TOKEN`），方言或免费商用切 **`voxcpm2`**（`openbmb/VoxCPM2`，原生 `48000Hz`）。Colab 作业清凭据与释卡按 [`colab-ssh-rclone`](../../colab-ssh-rclone/SKILL.md) 执行。
2. **`48000Hz` 统一锁死 + 批准 SHA 三元组强制匹配（仅心声 OS / 0人画外音 / 旁白走 Colab TTS，全集露脸开口镜 100% 原生直出跳过 TTS）**：
   - 逐条读取《`分集/第NN集/第NN集_台词生成表.csv`》（情绪列 `情绪导演指令`，自动兼容旧表 `VoxCPM2_情绪导演指令` / `CosyVoice2_情绪导演指令`）与第二棒签发的 **`声线母本批准清单.json`**，**强制匹配 `(角色, 说话/心声, approved_sha256)` 三元组**（未批准或 SHA 失配立即非零退出阻断）；
   - 以已批准 `48000Hz` 母本为音色底板 + 情绪导演指令合成并经 `[0.90, 1.15]` `atempo` 门禁（超限 `DIALOGUE_OVER_BUDGET` 阻断）统一导出 **`48000Hz` Mono `pcm_s16le`**：
     - **全集露脸开口镜（`Omni Flash 1.2` / 即梦 `Seedance 2.0` 原生直出）** ➔ **必须**标注 **`SKIP_FLOW_OMNI_NATIVE`**（或 `Omni原生直出`）或 **`SKIP_JIMENG_NATIVE`**，直接跳过单句 TTS 合成，100% 由视频模型原生直出音画（**彻底停用 `LatentSync 1.6` 等对口型模型**，严禁再走「闭嘴底片 + 对口型」路线或为刷口型生成单句对白；若跨段音色不齐，后期在 `P4A` 走纯音频换音色 VC：分离原生人声干轨 → 按第二棒批准声线母本做 1:1 帧同步转换 → 混回原生 SFX，零改画面）；
     - **全集心声 OS / 0人画外音 / 旁白** ➔ `分集/第NN集/台词音频/segment_XX_镜头YY_角色新姓名_心声.wav`（或 `_旁白.wav`，独立挂载至 `Lane 2 OS_Track` / `Lane 1`）。

---

## 环节 2：按 `cuts.csv` 生成防呆投喂手册与精准积分账单（`pack-delivery`）
<!-- anchor: pack_delivery -->

```powershell
# 1) 前置解锁模式（仅需 P1+P2 图资归位，免等音频即可先产 Flow 总表供 P4-0 开跑 720p）
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py pack-delivery --project-root "<项目根目录>" --episode "第01集" --flow-only
# 2) 完整正式模式（声线/台词/配乐齐备后补跑，生成含全量音频挂载的投喂总表与手册）
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py pack-delivery --project-root "<项目根目录>" --episode "第01集"
```

输出《`分集/第NN集/第NN集_多模态视频推流投喂手册.md`》（同步至 `05_台词配音与心声轨/`），核对投喂区块合规（含即梦后的 LibTV 通道）：
1. **Step 0（Flow 参考图准备与防过滤红线）**：Flow 人物卡严禁中文或历史真名，可用纯英文中性代号（如 `RoleScoutA`），只在当前 Project 内复用 `entity_id`。多图 `r2v` 用中性 ASCII 临时文件名传 `--ref`，英文词用客观外貌与参考锚定（防 `PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED`）；置顶红线：**Flow 开口镜走提示词原生普通话音画直出、不单独挂载本地音频文件，并发锁死 `x1`，画幅按项目 `aspect_ratio` 锁定（默认 `16:9` 横屏；竖屏 `9:16` 同步在 Flow 与即梦选 `9:16`）**。
2. **Step 1（Flow 逐段投喂卡 · 对齐模型分工与 `2026-12-05` 退役线）**：
   - **`Omni Flash 1.2`（人物细节动作与开口主力，`3 点/秒`）**：**凡含人物细节动作/表演（挥手/招手/手势/护脸/拥抱/推挤/摔打/游泳/近景表情）、具名主角或开口说话一律优先路由**；普通生成无订阅 **`≤ 10s`**（`4/6/8/10s`）、`Plus/Pro/Ultra` 付费 **`≤ 15s`**；**`Extend` 仅限付费订阅且单次 `+3–10s`**；支持 `Ingredients (≤ 7 图)` 与 `Frames`；开口镜第 7 项写明中文普通话台词原生直出，非开口动作镜锁闭嘴；
   - **`Veo 3.1 Lite`（空镜与极简位移主力，`5 点/条`）**：仅限纯 0 人物空镜 / 飞机载具 / 建筑推拉 / 爆炸火光 / 道具空镜，以及**极简人物走过 / 背影穿过 / 远景静立剪影**（**严禁挥手等人物肢体细节、近景表情表演与开口**）；`4s/6s` 仅 `Frames`（禁挂角色卡；含余量禁尾帧）；**`Ingredients ≤ 3 图` 仅限 `8s`**；
   - **`2026-12-05` 退役三模（`>= 2026-12-05` 硬阻断）**：`Veo 3.1 Quality`（禁 `Ingredients`，仅 `Text/Frames 4/6/8s`）、`Veo 3.1 Fast`、`Omni Flash 1.1`（仅离散 `4/6/8/10s`）；
   - **分辨率下载**：先生成 720p 过 `build-proxy-fcpxml` 代理时间线验片定稿（废片直接在 720p 阶段重抽）；定稿后仅对最终留用片段执行 Flow 站内 **0 积分免费导出原生 `1080p`**（4K 付费升格默认不启用）；附零占位符 7 要素英文一键复制框。
3. **Step 2（即梦 Seedance 2.0 投喂卡）**：明确挂 `@图片1` 首帧 + `@图片2` 角色肖像 + `@音频1` 已批准 `48000Hz` `2–3s .wav` 声线母本 + 中文音画提示词框。
4. **Step 2B（LibTV 生视频通道 · 即梦生视频之后）**：紧接即梦生视频提供自动/画布暂存通道（[`libtv-video-runner`](../../libtv-video-runner/SKILL.md)），直接消费本棒落盘的 `<在制工作区>/第三棒_视频推流投喂总表.json`，默认仅筛 `Seedance/即梦` 段（`--channel seedance`，绝不误跑 Flow 段），自动将 `@图片1/@图片2/@音频1` 转为 LibTV 原生 `{{Mixed 1..N}}` 槽位并剥离 `video_assets` 代码块，支持 0 积分画布暂存（`--stage-only`）或分波无水印直出。
5. **Step 3（配乐双路线 · Colab `ACE-Step 1.5` 或 MusicFX）**：支持 **Colab L4 `ACE-Step 1.5`（`ACE-Step/acestep-v15-xl-sft-diffusers`）** 按 Cue 批产纯器乐影视配乐（`48000Hz / 2ch / -18 LUFS`，趁 Flow 冷却窗并行直出），或附 3–4 条 Google Labs MusicFX 免费 `48000Hz` 纯器乐（`instrumental only, no vocals`）英文提示词。

---

## 环节 3：正式集静态九项齐套终检（`check-delivery` · 非零退出硬门禁）
<!-- anchor: check_delivery -->

> **九项静态门禁丝毫不松动**：即便前置使用了 `--flow-only` 先行开跑 Flow 720p，在音频就位后也**必须补跑完整 `pack-delivery` 与 `check-delivery` 达成 100% `PASS`**，方可启动 LibTV/Seedance `@音频1` 生视频或进入 `P4A` 超分/后期换音色/正式交付。

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py check-delivery --project-root "<项目根目录>" --episode "第01集"
```

逐项硬检九项必交物（任一未达标非零退出立即停机上报）：
1. `人物/`（双 `#FFFFFF` 纯白底图）
2. `声线/`（`2.00s–3.00s` `48000Hz Mono pcm_s16le` 说话+心声母本，匹配 `声线母本批准清单.json` 三元组）
3. `第NN集_视频提示词.md`（零占位符，与 `中间文件/提示词维护/视频提示词/第NN集/当前主稿.md` SHA-256 完全一致）
4. `首尾及关键帧/`（扁平唯一命名 `segment_XX_镜头YY_首帧/尾帧.png`，豁免 `need_tail_frame: false`）
5. `第NN集_分镜头脚本.xlsx`（标准 8 列（A4:H4））
6. `原视频段落/`（`segment_XX.mp4`）
7. `第NN集_字幕时间轴.csv`（UTF-8 BOM）及 `第NN集_字幕.srt`
8. `第NN集_台词生成表.xlsx` / `.csv`（标准 9 列）+ `台词音频/*.wav`（`48000Hz` 齐全）
9. `第NN集_剧本故事梗概与逐镜导演脚本.md`

---

## 环节 4（按需可选 · 即梦生视频之后）：LibTV 画布暂存 / 自动生视频（`libtv-video-runner`）

当第三棒 `check-delivery` 全部 `PASS`，且在即梦生视频之后需要用 **LibTV**（支持 `Seedance 2.5`、`Wan 3.0 Prime`、`Vidu Q4 Preview`、`Kling 4.0` 等多模型）批量画布暂存或自动补齐视频时，按需路由至 [`libtv-video-runner`](../../libtv-video-runner/SKILL.md)（完整参数、跨模型避坑与 12 个 `libtv_*` MCP 工具按需查阅该卡）：

```powershell
$LIBTV = "<WORKSPACE_ROOT>\.agents\skills\libtv-video-runner\scripts\libtv_runner.py"
# 1) 0 积分环境体检 + 消费第三棒投喂总表干跑预览（默认 --channel seedance，严禁误跑 Flow 段）
python $LIBTV doctor --json
python $LIBTV inspect-episode --project-root "<项目根目录>" --episode "第01集" --channel seedance --json
python $LIBTV batch --project-root "<项目根目录>" --episode "第01集" --channel seedance --model "Wan 3.0 Prime" --dry-run --json

# 2) （推荐）0 积分画布暂存：上传素材+建节点不触发 --run，供网页画布人工复核后运行
python $LIBTV batch --project-root "<项目根目录>" --episode "第01集" --channel seedance --model "Wan 3.0 Prime" --project-name "<项目_第01集_LibTV>" --stage-only --json

# 3) （须经用户明确确认算力/VIP 后执行）分波实跑直出无水印成片至 <在制工作区>/原始生成视频/segment_XX.mp4
python $LIBTV batch --project-root "<项目根目录>" --episode "第01集" --channel seedance --model "Wan 3.0 Prime" --project-name "<项目_第01集_LibTV>" --max-count 3 --json
```

- **硬红线与合流约定**：强制 `SingleFlightLock` + **零自动重试** + 算力不足（`1200000136`）硬熔断停机（exit `2`）+ 非 VIP 严禁传 `--vip`；未经用户明确确认算力绝不触发实跑 `--run`。默认落盘目录自动对齐 `<中间文件/在制工作区/第NN集>/原始生成视频/segment_XX.mp4`（需跑全集/指定 Flow 段时可显式改传 `--channel all`）。

---

前置 `--flow-only` 产出总表后即可先由第四棒前置 **`P4-0`（[`flow-video-runner`](../../flow-video-runner/SKILL.md)）** 分波跑 720p 生视频并趁冷却窗并行推进本棒 Colab 音频（`VoxCPM 2` / `IndexTTS-2.5` / `ACE-Step 1.5`）；音频齐备且 `check-delivery` 全部 `PASS` 后向根主控回传 `≤ 15 行` 摘要，即梦 `Seedance 2.0` 或后置 **`libtv-video-runner`** 补齐后落盘至同一 `<在制工作区>/原始生成视频/` 目录，无缝衔接 `video-recreation-p4`（`build-proxy-fcpxml` 720p 代理定稿 → 定稿段 1K 替换与按需纯音频 VC 换音色 → Relink 升格）。
