# 视频复刻 SOP 全量技能路由表（按需查阅）

> 本文件由 `sop_lint.py --fix` 根据 `sop/registry.yaml` 与 `sop/facts.yaml` 自动生成，供主控与维护者按需查阅；已从根目录 `AGENTS.md` 外置，避免每次冷启动向 Antigravity 与 Codex 双端重复注入 7.8KB。

<!-- SOP:BEGIN agents_routing -->
> 当前 SOP 版本：**V4.9**（由 `sop/facts.yaml` 统一生成，请勿手改本自动区块）

```mermaid
flowchart LR
  P1["P1 拆片与圣经 (W1..W4)"] --> P2["P2 分波生成 (P2_WAVE_GENERATION)"]
  P2 --> P3["P3 交付核验 (P3_DELIVERY_VERIFY)"]
  P3 --> P4_0["P4-0 生视频入库 (WAIT_HUMAN_VIDEO_DROP)"]
  P4_0 --> P4A["P4A 超分与母版·代理与超分 (P4A_COLAB_VSR_AND_FCPXML)"]
  P4A --> P4B["P4B 终检与封板 (P4B_MASTER_VERIFY / ALL_DONE)"]
  P3 -. "可选·并行 P4A" .-> ext_voice_dubbing_studio["扩展: voice-dubbing-studio"]
  ext_voice_dubbing_studio -.-> P4B
  P3 -. "可选·并行 P4A" .-> ext_flow_music_bgm["扩展: flow-music-bgm"]
  ext_flow_music_bgm -.-> P4B
  P3 -. "可选·并行 P4A" .-> ext_colab_video_translate["扩展: colab-video-translate"]
  ext_colab_video_translate -.-> P4B
```

| 触发口令 / 任务类型 | 合法状态枚举（主棒） | 按需直达的独立 Skill | 职责摘要 |
| :--- | :--- | :--- | :--- |
| `视频复刻` / `复刻主控` / `主控开跑` | - | [`video-recreation/SKILL.md`](../SKILL.md) | 超薄总控路由器 + 公共 scripts/ 宿主（按 phase-status 分发各棒，零跨棒通读） |
| `第一棒` / `P1` / `视频切分` / `出脚本和视频提示词` / `P1-窗1` / `P1-窗2` / `P1-窗3` / `P1-窗4` | `P1_A_CUT_AND_BIBLE` / `P1_B_SCENE_DIRECT_WRITE` / `W1_COLAB_TRANSNET_SPLIT` / `W2_OPUS_BIBLE_AND_MODEL_LOCK` / `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` / `W4_MERGE_TABLES_AND_ALIGNMENT` | [`video-recreation-p1/SKILL.md`](../../video-recreation-p1/SKILL.md) | 第一棒：切分/ASR、导演圣经路由锁模、微场次出词双盲审与合稿三表终检（按窗单卡 w1–w4） |
| `第二棒` / `P2` / `跑批次生图` / `做声线母本` / `Wave 1/2/3/4` | `P2_PLAN_BATCHES` / `P2_RUN_BATCHES` / `P2_WAVE_GENERATION` | [`video-recreation-p2/SKILL.md`](../../video-recreation-p2/SKILL.md) | 第二棒：48kHz 声线母本、两阶 prototype-sheet 与生图三选一（codex/local/flow）分波出图双检 |
| `第三棒` / `P3` / `克隆台词` / `生成投喂手册` / `九项终检` / `第三棒LibTV` | `P3_DELIVERY_VERIFY` / `WAIT_HUMAN_VIDEO_DROP` | [`video-recreation-p3/SKILL.md`](../../video-recreation-p3/SKILL.md) | 第三棒：--flow-only 解锁生视频、冷却窗并行心声/旁白与配乐、投喂手册与静态九项终检 |
| `第四棒` / `P4` / `P4-0` / `第四棒生视频` / `Veo/Omni生视频` / `Flow生视频` / `第四棒A/P4A` / `第四棒B/P4B` / `超分换音色` / `生成FCPXML` / `成片终检` / `封板` | `P4A_COLAB_VSR_AND_FCPXML` / `P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE` | [`video-recreation-p4/SKILL.md`](../../video-recreation-p4/SKILL.md) | 第四棒：P4-0 生视频入库、P4A 720p 代理定稿/原生 1K 直通与缺口超分/FCPXML、P4B 两步封板（60fps 按需加载） |
| `改图` / `单帧返修` / `某张图重画` / `转场重对齐` | - | [`video-recreation-fix/SKILL.md`](../../video-recreation-fix/SKILL.md) | 按需专项：定点改图、单帧返修与转场重对齐（改图前三选一：codex/local/flow） |
| `P4-0` / `Veo/Omni生视频` / `Flow生视频` / `Flow自动出片` / `Flow分波生视频` / `第四棒生视频` / `flow-video-runner` | `WAIT_HUMAN_VIDEO_DROP` | [`flow-video-runner/SKILL.md`](../../flow-video-runner/SKILL.md) | P4-0 执行器：Flow 防限流单飞锁分波生视频（先 720p 代理定稿再 0 积分换原生 1080p） |
| `Flow生图` / `gflow生图` / `Flow自动生图` / `Flow 4x生图` / `Flow 1x生图` / `Nano Banana批量生图` / `Flow 4K放大` / `flow-image-runner` | - | [`flow-image-runner/SKILL.md`](../../flow-image-runner/SKILL.md) | P2 执行器：Flow Ultra 0 积分 4x 纯 1K 自动生图、双池路由与 4K 按需放大 |
| `LibTV生视频` / `LibTV生图` / `libtv出片` / `LibTV批量生视频` / `LibTV剧集出片` / `LibTV画布暂存` / `第三棒LibTV` / `libtv-video-runner` | - | [`libtv-video-runner/SKILL.md`](../../libtv-video-runner/SKILL.md) | 第三棒后置执行器：消费投喂总表执行 LibTV 0 积分画布暂存或分波出片并合流至原始生成视频 |
| `video-prompt-writer`（按需参考） | - | [`video-prompt-writer/SKILL.md`](../../video-prompt-writer/SKILL.md) | P1 执笔参考：导演脚本、分镜头表、台词表、字幕与双轨视频提示词格式规范 |
| `character-scene-style`（按需参考） | - | [`character-scene-style/SKILL.md`](../../character-scene-style/SKILL.md) | P1/P2 参考：人物四维设计、场景规范、防同脸干净度与正式集九项交付结构 |
| `精配音` / `零拉伸配音` / `配音流水线` / `声音模仿` / `视频配音` / `Colab配音` / `H200配音` / `第一集配音返修` / `译制精配音` / `口型对齐配音` / `voice-dubbing-studio` / `启动IndexTTS` / `启动Fish Speech` / `跑开源TTS` | 插槽 `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` | [`voice-dubbing-studio/SKILL.md`](../../voice-dubbing-studio/SKILL.md) | 独立影视级零拉伸后期配音引擎（合并原 Colab 声音模仿与 V2.0 锁音色/Flow-190ms 口型对齐/盲听 HTML/DRT 交付，支持独立返修、复刻解耦与译制精配） |
| `用Colab` / `SSH连Colab` / `跑云端算力` / `Colab直连G盘` / `colab-ssh-rclone` | - | [`colab-ssh-rclone/SKILL.md`](../../colab-ssh-rclone/SKILL.md) | 外部参考：Colab 云端算力双通道（零 SSH colab-av 优先 + rclone G 盘直连 + SSH 回退）与强释卡回收规范 |
| `h3出片` / `H3出片` / `用H3生视频` / `故事板H3出片` / `MiniMax-H3出片` | - | [`h3-chupian/SKILL.md`](../../h3-chupian/SKILL.md) | 外部参考：故事板+人物图转 MiniMax-H3 Colab 出片（默认零 SSH）与抽帧质检 |
| `image-style-reference`（按需参考） | - | [`image-style-reference/SKILL.md`](../../image-style-reference/SKILL.md) | 外部参考：画风参考库查询与复用（S001–S144） |
| `character-face-hair-reference`（按需参考） | - | [`character-face-hair-reference/SKILL.md`](../../character-face-hair-reference/SKILL.md) | 外部参考：人物骨相/发型参考库与 7 维公式（A001–A007 / B001–B024 / H001–H042） |
| `生成BGM` / `生视频后配乐` / `做配乐` / `Flow Music配乐` / `自动配乐` / `给这一集配乐` / `批量生成BGM` / `出分轨BGM` / `flow-music-bgm` / `用fmusic生成` | 插槽 `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` | [`flow-music-bgm/SKILL.md`](../../flow-music-bgm/SKILL.md) | 生视频后自动 BGM 配乐工作流（48kHz 无损 WAV 与 4 轨 Stems 分轨，可选与 P4A 并行） |
| `翻译Skill` / `视频翻译` / `视频译制` / `外语视频翻译` / `译制配音` / `人声分离` / `伴奏分离` / `Demucs分离` / `Colab转写` / `提取字幕` / `批量朗读` / `音视频混音封装` / `colab-video-translate` / `colab-av` | 插槽 `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` | [`colab-video-translate/SKILL.md`](../../colab-video-translate/SKILL.md) | 零 SSH Colab 视频翻译与音视频处理（人声伴奏分离、转写、字幕翻译校对、译制配音与本地零 GPU 混音，可选与 P4A 并行） |
| `外协复刻` / `零AGY复刻` / `近零额度复刻` / `ext_bridge` / `AI Studio写提示词` / `GPT审图` / `api审图` / `Gemini桌面端审图` / `历史片复刻` / `16:9转9:16` / `historical_9x16` / `16:9复刻16:9` / `video_eye` / `ab_split_qc` / `video-recreation-ext-collab` | - | [`video-recreation-ext-collab/SKILL.md`](../../video-recreation-ext-collab/SKILL.md) | 视频复刻 0agy 外协补充总纲（挂入现有 P1–P4/fix 主链路由，不另立平行路由；含通用 0agy 工具链 + 16:9→9:16 流派 --profile historical_9x16 + 16:9→16:9 流派预留空位） |
| `anime-pipeline`（按需参考） | - | [`anime-pipeline/SKILL.md`](../../anime-pipeline/SKILL.md) | 外部业务线：AI 动漫六步总控路由（S1–S6 与 B2，经 sop_route 索引） |
| `anime-s1-script`（按需参考） | - | [`anime-s1-script/CARD.md`](../../anime-s1-script/CARD.md) | 外部业务线：动漫 S1 原视频生剧本与少儿科普分段编剧 |
| `anime-s2-character`（按需参考） | - | [`anime-s2-character/CARD.md`](../../anime-s2-character/CARD.md) | 外部业务线：动漫 S2 角色生成与单集增量资产建库 |
| `anime-s3-storyboard-jimeng`（按需参考） | - | [`anime-s3-storyboard-jimeng/CARD.md`](../../anime-s3-storyboard-jimeng/CARD.md) | 外部业务线：动漫 S3 剧本生黑白宫格故事板与即梦提示词 |
| `anime-b2-jimeng-video`（按需参考） | - | [`anime-b2-jimeng-video/CARD.md`](../../anime-b2-jimeng-video/CARD.md) | 外部业务线：动漫 B2 即梦画布生视频与回流验片拼接 |
| `anime-b3-flow-video`（按需参考） | - | [`anime-b3-flow-video/CARD.md`](../../anime-b3-flow-video/CARD.md) | 外部业务线：动漫 B3 Google Flow Omni 分段出片与物理硬切封板 |
| `anime-s4-jimeng-to-h3`（按需参考） | - | [`anime-s4-jimeng-to-h3/CARD.md`](../../anime-s4-jimeng-to-h3/CARD.md) | 外部业务线：动漫 S4 即梦转 H3 作业打包 |
| `anime-s5-drive-upload`（按需参考） | - | [`anime-s5-drive-upload/CARD.md`](../../anime-s5-drive-upload/CARD.md) | 外部业务线：动漫 S5 素材上传 Google Drive |
| `anime-s6-colab-video`（按需参考） | - | [`anime-s6-colab-video/CARD.md`](../../anime-s6-colab-video/CARD.md) | 外部业务线：动漫 S6 Colab H3 云端出片与验收 |
| `ai-anime-series`（按需参考） | - | [`ai-anime-series/SKILL.md`](../../ai-anime-series/SKILL.md) | 外部业务线：AI 动画单元剧旧版全流程工作流 |
| `kids-science-script`（按需参考） | - | [`kids-science-script/SKILL.md`](../../kids-science-script/SKILL.md) | 外部业务线：7-10 岁少儿 3 分钟互动科普动画编剧与一致性审计 |
| `sop-add-skill`（按需参考） | - | [`sop-add-skill/SKILL.md`](../../sop-add-skill/SKILL.md) | 外部维护工具：视频复刻 SOP 新增 Skill 登记与冲突检查 |
<!-- SOP:END -->

<!-- SOP:BEGIN channel_routing -->
### 三层分流矩阵（自动同步自 `sop/channels.yaml`）

> **执行顺序**：L1 本地确定性程序先跑 → L2 程序做不了的判断/写作才交 LLM（GPT 默认 `api`，点名切 `codex`；看图写词与视觉盲审恒留 Gemini）→ L3 按模式选标准（AGY 内部）或外协（近零 AGY）。
> **联动事实源**：双通道 `global:codex-sol-commander/SKILL.md` · 外协 `.agents/skills/video-recreation-ext-collab/SKILL.md`；P2 / fix 生图后端仍须先 `ask_question` 三选一。

| 模式 | 切换口令 |
| :--- | :--- |
| `standard` 标准模式 | `视频复刻` / `复刻主控` / `主控开跑` |
| `ext` 外协补充（0agy · 流派 A 16:9→9:16 / 流派 B 16:9→16:9 留空） | `外协复刻` / `零AGY复刻` / `近零额度复刻` / `ext_bridge` / `历史片复刻` / `16:9转9:16` / `historical_9x16` / `16:9复刻16:9` / `ab_split_qc` |

| 通道 | 说明 | 切换口令 |
| :--- | :--- | :--- |
| `program` 本地确定性程序 | batch_ops.py / cloud_pipeline.py / ext_bridge.py / flow_*_runner.py 等可复用脚本，零 LLM 额度 | （自动） |
| `api` GPT api · primary（默认） | OPENAI_BASE_URL=https://api.openai.com/v1 · gpt-6.3-astra（高并发批量默认 high；深度终审/直派核查支持 max + /v1/responses SSE + 低并发 ≤ 3–5 路），强制经 tools/openai_api_guard（私有配置共享并发池，单工作区可配置并发预算，429 退避）；默认不走 SecondaryAPI（api.secondary-gateway.example） | `走api` / `用API` |
| `codex` GPT codex（点名） | gpt-6.2-sol via codex_sol_bridge（codex_sol_run / codex_sol_reply 同集复用 thread_id），禁手拼 codex exec | `派codex` / `让codex干活` / `指挥codex` / `交给gpt/codex` |
| `api_vision` GPT api 视觉审图 · primary（静态审图主力） | OPENAI_BASE_URL=https://api.openai.com/v1 · 默认 gpt-6.3-astra（via tools/openai_api_guard；批量默认 high，跨板终审/深度连贯性核查推荐 max 走 /v1/responses SSE），承担 P1 盲审 / P2 4x 选优 / 历史片 9:16 首尾帧多图比对 / L4-1 抽帧审图，支持 segment_then_scene 同会话连贯审图（已全面替代已弃用的 gemini-relay） | `GPT审图` / `api审图` |
| `gemini_agy` Gemini AGY 内部 | Neon（看图写词、P1 盲审 XHigh、P2/fix 持图双检 High）/ Hydrogen（Root/W1 调度与工具中继）经 invoke_subagent / swarm | `Gemini自审` |
| `ext_aistudio` AI Studio（外协） | ext_bridge pack-w2 / pack-w3 投喂 Google AI Studio 直看原片写词 | `AI Studio写提示词` |
| `gemini_official_video` 官方 Gemini API（专责原生动态视频） | GEMINI_API_KEY 直连官方 Interactions + Files API（video_eye.py / gemini_api_adapter.py / gemini_video MCP）：纯 Gemini 4 V2 定型（L1/L2/L3 全锁 gemini-4-neon，默认 high、允许同链一致 medium、硬禁 low；V2 整集 L1 总根 2.5 FPS high + 星形 previous_interaction_id 吃满 95% 缓存 + 高动尾部补看；L4-2 锁 gemini-4-hydrogen 强制 high 分辨率 + medium 思考）；整集复用 file_uri，专责原生动态视频拆解与 L4-2 分屏精检，禁作静态审图 | `官方API拆片` / `官方Gemini拆视频` |
| `gemini_relay_vision` Gemini 中转 API（已弃用 · DEPRECATED） | 已于 2026-12-05 正式弃用，所有静态审图统一切换至 GPT api 视觉通道（api_vision · gpt-6.3-astra）；仅保留 ID 供历史兼容，禁止新任务路由 | （自动） |
| `ext_gemini_desktop` Gemini 桌面端（外协） | ext_bridge pack-p1-audit / pack-p2-qc 图板投喂，每轮附件 ≤ 10 | `Gemini桌面端审图` |
| `agy_exclusive` AGY 独占工具单步 | image-generator / codex_image_bridge / gflow / libtv MCP，由 AGY 轻量路由代跑单步落盘后交回 | （自动） |

| 环节 | 状态 | Skill | L1 程序先跑 | LLM·标准 | LLM·外协 | 视觉审校（标准 / 外协） | 点名备选 | 禁用 | 备注 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **P1-W1** | `W1_COLAB_TRANSNET_SPLIT` / `P1_A_CUT_AND_BIBLE` | [`video-recreation-p1/SKILL.md`](../../video-recreation-p1/SKILL.md) | cloud_pipeline.py Colab TransNet 切分 + ASR（零 SSH 优先） | `gemini_agy` Gemini AGY 内部 | `program` 本地确定性程序 | - | - | `codex` | 仅调度；无写作判断 |
| **P1-W2** | `W2_OPUS_BIBLE_AND_MODEL_LOCK` | [`video-recreation-p1/SKILL.md`](../../video-recreation-p1/SKILL.md) | ext_bridge.py pack-w2（外协打包） | `gemini_agy` Gemini AGY 内部 | `ext_aistudio` AI Studio（外协） | - | `gemini_official_video` 官方 Gemini API（专责原生动态视频） | `api`、`codex`、`gemini_relay_vision` | --profile historical_9x16 写词默认直走 gemini_official_video（hist-run · gemini-4-neon medium），严禁走 ext_aistudio 与 01/02_aistudio_* 模板；常规看片拆分写导演圣经与锁模：外协支持 AI Studio 或官方 Gemini API（同款原生 FPS+分辨率）；禁中转（无视频 FPS/分辨率上传） |
| **P1-W3** | `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` / `P1_B_SCENE_DIRECT_WRITE` | [`video-recreation-p1/SKILL.md`](../../video-recreation-p1/SKILL.md) | ext_bridge.py pack-w3 / validate-p1 / pack-p1-audit / merge-p1-audit | `gemini_agy` Gemini AGY 内部 | `ext_aistudio` AI Studio（外协） | `gemini_agy` Gemini AGY 内部 / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `gemini_official_video` 官方 Gemini API（专责原生动态视频）、`ext_gemini_desktop` Gemini 桌面端（外协） | `api`、`codex`、`gemini_relay_vision` | --profile historical_9x16 写词默认直走 gemini_official_video（hist-run · gemini-4-neon medium），严禁走 ext_aistudio 与 01/02_aistudio_* 模板；常规写词走 AI Studio 或官方 Gemini API（原生 FPS+分辨率）；外协静态盲审默认走 GPT api 视觉通道（api_vision · gpt-6.3-astra，gemini-relay 已弃用），严禁用官方 API 审静态图，author != inspector |
| **P1-W4** | `W4_MERGE_TABLES_AND_ALIGNMENT` | [`video-recreation-p1/SKILL.md`](../../video-recreation-p1/SKILL.md) | 本地零额度确定性 W4 合稿（ext_bridge / p1_w4）+ stamp-visual-audit + 对齐终检 | `api` GPT api · primary（默认） | `program` 本地确定性程序 | - | `codex` GPT codex（点名） | - | 程序产出三表后，仅剩判断/修稿才交 GPT |
| **P2** | `P2_PLAN_BATCHES` / `P2_RUN_BATCHES` / `P2_WAVE_GENERATION` | [`video-recreation-p2/SKILL.md`](../../video-recreation-p2/SKILL.md) | batch_ops.py plan-batches / quota-reserve / save-unit / finalize + flow_image_runner.py | `api` GPT api · primary（默认） | `program` 本地确定性程序 | `gemini_agy` Gemini AGY 内部 / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `codex` GPT codex（点名）、`ext_gemini_desktop` Gemini 桌面端（外协） | `gemini_official_video`、`gemini_relay_vision` | 生图后端三选一须先 ask_question；外协静态多图质检（4x 选优/历史片 9:16 首尾帧对比）默认走 GPT api 视觉通道（api_vision · gpt-6.3-astra，gemini-relay 已弃用）；禁官方 Gemini API 审静态图；local 生图走 agy_exclusive；生图后端 `codex`/`local`/`flow` |
| **P3** | `P3_DELIVERY_VERIFY` | [`video-recreation-p3/SKILL.md`](../../video-recreation-p3/SKILL.md) | batch_ops.py pack-delivery / check-delivery + Colab 心声旁白与配乐 | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | - | `codex` GPT codex（点名） | - | libtv MCP 由 AGY 单步中继 |
| **P4-0** | `WAIT_HUMAN_VIDEO_DROP` | [`flow-video-runner/SKILL.md`](../../flow-video-runner/SKILL.md) | flow-video-runner 单飞锁分波生视频 + build-proxy-fcpxml | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | - | `codex` GPT codex（点名） | - | gflow MCP 由 AGY 单步中继 |
| **P4A** | `P4A_COLAB_VSR_AND_FCPXML` | [`video-recreation-p4/SKILL.md`](../../video-recreation-p4/SKILL.md) | ab_split_qc.py（16:9→9:16 片段级 AB 分屏与 L4 质检）+ cloud_pipeline.py Colab 超分/换音色 + build-fcpxml | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | `api_vision` GPT api 视觉审图 · primary（静态审图主力） / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `codex` GPT codex（点名）、`gemini_official_video` 官方 Gemini API（专责原生动态视频） | `gemini_relay_vision` | historical_9x16 必过三级漏斗：L4-0（本地 ffprobe/OpenCV 硬检）→ L4-1（api_vision · gpt-6.3-astra）→ L4-2（官方 gemini_official_video · gemini-4-hydrogen 强制 high+medium 去音频）；gemini-relay 已弃用 |
| **P4B** | `P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE` | [`video-recreation-p4/SKILL.md`](../../video-recreation-p4/SKILL.md) | phase4-verify-master / phase4-confirm-master（人工签字不变，可选附验 P4A 产出的 qc_summary.json） | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | - | `codex` GPT codex（点名） | `gemini_relay_vision` | 仅做最终母带技术规格门禁与人工回看两步封板（gemini-relay 已弃用） |
| **fix** | （按需） | [`video-recreation-fix/SKILL.md`](../../video-recreation-fix/SKILL.md) | batch_ops.py 定位与归位 | `api` GPT api · primary（默认） | `program` 本地确定性程序 | `gemini_agy` Gemini AGY 内部 / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `codex` GPT codex（点名）、`ext_gemini_desktop` Gemini 桌面端（外协） | `gemini_official_video`、`gemini_relay_vision` | 重绘后端三选一须先 ask_question；外协视觉诊断与静态复检统一走 GPT api 视觉通道（api_vision · gpt-6.3-astra，gemini-relay 已弃用），禁官方 Gemini API 审静态图；生图后端 `codex`/`local`/`flow` |
<!-- SOP:END -->
