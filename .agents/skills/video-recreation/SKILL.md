---
name: video-recreation
description: "视频复刻总控路由器与公共scripts宿主（按phase-status分发各棒）。触发：「视频复刻」「复刻主控」「主控开跑」。"
---

# 视频复刻 V4.7 · 轻量总控路由器（Root）

> **🛑 顶层绝对红线（Skill 即流程 · 遇错即停）**：任意云端任务、脚本门禁（`verify-*` / `stamp-visual-audit` / `voice-audit` / `quota-reserve` / `quota-reconcile` / `finalize` / `check-delivery` / `build-proxy-fcpxml` / `build-fcpxml` / `phase4-verify-master` / `phase4-confirm-master`）返回非零退出码或双盲审打回 1 次仍未过时，**一律原地停机保留现场上报，严禁 `--force-local`、篡改校验、伪造通过或跳步**。

## 一、根主控窗口（Root）六不准与轻量铁律
<!-- anchor: redlines -->

- **推荐模型**：池 A `gemini-4-hydrogen-medium`（全集常驻上下文 `≤ 15k Tokens`）。
- **六不准**：严禁看图、严禁通读各棒子卡/细则、严禁直接跑批处理脚本、严禁写业务大文件、严禁越级直调一线工兵、严禁向旧主管续命（每棒/每窗全新微主管按 `phase-status` 无损接力）。
- **输出上限**：Plan Mode 调 `exit_plan_mode`，普通模式输出 `≤ 10 行` 派单计划；验收后向用户输出 `≤ 15 行` 摘要。
- **派单铁律**：派发微主管时，**Prompt 中必须只指定当前这一棒（乃至当前单个窗口/环节）的唯一独立 Skill 路径**，严禁让微主管跨棒通读其它棒次规则！
- **生图后端三选一前置确认（P2 与定点改图必守）**：凡即将进入生图或改图（`P2` / `fix`），若用户本轮指令未明确指定后端，**Root 必须先调用 `ask_question` 让用户三选一**——① **`codex`**（本机桌面端 Codex 独立子代理 `codex_image_bridge` MCP，0 Gemini 生图额度，1 镜 1 独立隔离进程，支持单镜 `resume` 微调）、② **`local`**（Antigravity 本地内置 `image-generator`，`≤ 2` 并发 + `60` 次配额硬闸门）或 ③ **`flow`**（Google Flow `flow-image-runner` / `flow_image_runner.py --adapter video-recreation-p2`，Ultra 5x **0 积分**、默认 `4x` 选优纯 1K 原生交付、一轮复用单 Project（--project-rotate-tiles 0）、双池 `auto` 路由、全局单飞锁 + 合并 10m `≤ 8` token + 零自动重试，自动回调 `batch_ops.py save-unit`）——确认后在派单首行显式传入 `IMAGE_BACKEND=codex|local|flow`，**严禁未确认就私自默认生图消耗额度**。

## 二、全四棒状态机 → 按棒独立 Skill 精准路由表
<!-- anchor: stage_routing -->

> 公共脚本目录固定保留于 `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/`（`batch_ops.py` / `cloud_pipeline.py` 等全棒共用，严禁挪动）。
> 查当前进度唯一命令：`python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第NN集>"`
> 精准任务路由入口：`python tools/skill_index.py route "<口令或task_id>"`（按 `index.yaml` 与 `sop/channels.yaml` 下发对应派单卡，AGY 仅承担路由、`agy_exclusive` 单步中继、门禁核验与上报）。

<!-- SOP:BEGIN stage_overview -->
### 四棒主链与扩展插槽总览（V4.9 · 自动同步自 `sop/facts.yaml` 与 `sop/registry.yaml`）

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

| 棒次 | 名称 | 主棒 Skill | 合法 `phase-status` 状态枚举 |
| :--- | :--- | :--- | :--- |
| **P1** | 拆片与圣经 | [`video-recreation-p1/SKILL.md`](../video-recreation-p1/SKILL.md) | `P1_A_CUT_AND_BIBLE` / `P1_B_SCENE_DIRECT_WRITE` / `W1_COLAB_TRANSNET_SPLIT` / `W2_OPUS_BIBLE_AND_MODEL_LOCK` / `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` / `W4_MERGE_TABLES_AND_ALIGNMENT` |
| **P2** | 分波生成 | [`video-recreation-p2/SKILL.md`](../video-recreation-p2/SKILL.md) | `P2_PLAN_BATCHES` / `P2_RUN_BATCHES` / `P2_WAVE_GENERATION` |
| **P3** | 交付核验 | [`video-recreation-p3/SKILL.md`](../video-recreation-p3/SKILL.md) | `P3_DELIVERY_VERIFY` / `WAIT_HUMAN_VIDEO_DROP` |
| **P4** | 超分与母版 | [`video-recreation-p4/SKILL.md`](../video-recreation-p4/SKILL.md) | `P4A_COLAB_VSR_AND_FCPXML` / `P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE` |

**已挂载扩展插槽（`role: extension`）**：

| 扩展 Skill | 挂载位置（after → before） | 模式 | 完成判定（`done_when`） |
| :--- | :--- | :--- | :--- |
| [`voice-dubbing-studio/SKILL.md`](../voice-dubbing-studio/SKILL.md) | `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` | 可选 · 并行 `P4A` | `分集/{ep}/dubbing_studio_delivery/04_核验/dubbing_delivery_manifest.json` |
| [`flow-music-bgm/SKILL.md`](../flow-music-bgm/SKILL.md) | `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` | 可选 · 并行 `P4A` | `分集/{ep}/bgm/bgm_manifest.md` |
| [`colab-video-translate/SKILL.md`](../colab-video-translate/SKILL.md) | `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` | 可选 · 并行 `P4A` | `分集/{ep}/translate/translate_manifest.json` |

**全量合法状态枚举（按主链判定顺序）**：`W1_COLAB_TRANSNET_SPLIT` → `W2_OPUS_BIBLE_AND_MODEL_LOCK` → `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` → `W4_MERGE_TABLES_AND_ALIGNMENT` → `P1_A_CUT_AND_BIBLE` → `P1_B_SCENE_DIRECT_WRITE` → `P2_PLAN_BATCHES` → `P2_RUN_BATCHES` → `P2_WAVE_GENERATION` → `P3_DELIVERY_VERIFY` → `WAIT_HUMAN_VIDEO_DROP` → `P4A_COLAB_VSR_AND_FCPXML` → `P4B_MASTER_VERIFY` → `WAIT_HUMAN_MASTER_REVIEW` → `ALL_DONE`
<!-- SOP:END -->

## 三、多方协作红线与派单边界（通道以 `sop/channels.yaml` 为准）
<!-- anchor: dispatch_boundary -->

- **AGY 职责收窄**：仅做任务路由（`skill_index.py route`）、`agy_exclusive` 单步中继（`image-generator` / `codex_image_bridge` / `gflow` / `libtv` MCP）、门禁核验（`verify-*` / `stamp-visual-audit` / `voice-audit` / `finalize` / `check-delivery` / `phase4-*`）与遇错即停上报；其余按下方 `channel_routing` 三层分流矩阵下放。
- **跨棒不可逾越红线**：`author ≠ inspector`；官方 Gemini API 仅用于原生动态视频拆解与 L4-2 分屏精检（严禁静态审图）；GPT API（`tools/openai_api_guard`）私有配置共享并发池与单工作区预算，`gemini-relay` 已正式弃用；P2/fix 生图前必先 `ask_question` 三选一（`codex`/`local`/`flow`）；声音复刻与配音禁用本地 GPU（只走 Colab 云端或视频原生音画）；全链路禁水印；根主控严禁看图与越级直调工兵。
- **原手写四棒详表与三核分层细则（供外协/架构核对按需查阅，AGY 不必通读）**：[`references/root-dispatch-details.md`](./references/root-dispatch-details.md) · [`references/master-controller-quota-routing.md`](./references/master-controller-quota-routing.md)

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
| **P1-W1** | `W1_COLAB_TRANSNET_SPLIT` / `P1_A_CUT_AND_BIBLE` | [`video-recreation-p1/SKILL.md`](../video-recreation-p1/SKILL.md) | cloud_pipeline.py Colab TransNet 切分 + ASR（零 SSH 优先） | `gemini_agy` Gemini AGY 内部 | `program` 本地确定性程序 | - | - | `codex` | 仅调度；无写作判断 |
| **P1-W2** | `W2_OPUS_BIBLE_AND_MODEL_LOCK` | [`video-recreation-p1/SKILL.md`](../video-recreation-p1/SKILL.md) | ext_bridge.py pack-w2（外协打包） | `gemini_agy` Gemini AGY 内部 | `ext_aistudio` AI Studio（外协） | - | `gemini_official_video` 官方 Gemini API（专责原生动态视频） | `api`、`codex`、`gemini_relay_vision` | --profile historical_9x16 写词默认直走 gemini_official_video（hist-run · gemini-4-neon medium），严禁走 ext_aistudio 与 01/02_aistudio_* 模板；常规看片拆分写导演圣经与锁模：外协支持 AI Studio 或官方 Gemini API（同款原生 FPS+分辨率）；禁中转（无视频 FPS/分辨率上传） |
| **P1-W3** | `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` / `P1_B_SCENE_DIRECT_WRITE` | [`video-recreation-p1/SKILL.md`](../video-recreation-p1/SKILL.md) | ext_bridge.py pack-w3 / validate-p1 / pack-p1-audit / merge-p1-audit | `gemini_agy` Gemini AGY 内部 | `ext_aistudio` AI Studio（外协） | `gemini_agy` Gemini AGY 内部 / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `gemini_official_video` 官方 Gemini API（专责原生动态视频）、`ext_gemini_desktop` Gemini 桌面端（外协） | `api`、`codex`、`gemini_relay_vision` | --profile historical_9x16 写词默认直走 gemini_official_video（hist-run · gemini-4-neon medium），严禁走 ext_aistudio 与 01/02_aistudio_* 模板；常规写词走 AI Studio 或官方 Gemini API（原生 FPS+分辨率）；外协静态盲审默认走 GPT api 视觉通道（api_vision · gpt-6.3-astra，gemini-relay 已弃用），严禁用官方 API 审静态图，author != inspector |
| **P1-W4** | `W4_MERGE_TABLES_AND_ALIGNMENT` | [`video-recreation-p1/SKILL.md`](../video-recreation-p1/SKILL.md) | 本地零额度确定性 W4 合稿（ext_bridge / p1_w4）+ stamp-visual-audit + 对齐终检 | `api` GPT api · primary（默认） | `program` 本地确定性程序 | - | `codex` GPT codex（点名） | - | 程序产出三表后，仅剩判断/修稿才交 GPT |
| **P2** | `P2_PLAN_BATCHES` / `P2_RUN_BATCHES` / `P2_WAVE_GENERATION` | [`video-recreation-p2/SKILL.md`](../video-recreation-p2/SKILL.md) | batch_ops.py plan-batches / quota-reserve / save-unit / finalize + flow_image_runner.py | `api` GPT api · primary（默认） | `program` 本地确定性程序 | `gemini_agy` Gemini AGY 内部 / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `codex` GPT codex（点名）、`ext_gemini_desktop` Gemini 桌面端（外协） | `gemini_official_video`、`gemini_relay_vision` | 生图后端三选一须先 ask_question；外协静态多图质检（4x 选优/历史片 9:16 首尾帧对比）默认走 GPT api 视觉通道（api_vision · gpt-6.3-astra，gemini-relay 已弃用）；禁官方 Gemini API 审静态图；local 生图走 agy_exclusive；生图后端 `codex`/`local`/`flow` |
| **P3** | `P3_DELIVERY_VERIFY` | [`video-recreation-p3/SKILL.md`](../video-recreation-p3/SKILL.md) | batch_ops.py pack-delivery / check-delivery + Colab 心声旁白与配乐 | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | - | `codex` GPT codex（点名） | - | libtv MCP 由 AGY 单步中继 |
| **P4-0** | `WAIT_HUMAN_VIDEO_DROP` | [`flow-video-runner/SKILL.md`](../flow-video-runner/SKILL.md) | flow-video-runner 单飞锁分波生视频 + build-proxy-fcpxml | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | - | `codex` GPT codex（点名） | - | gflow MCP 由 AGY 单步中继 |
| **P4A** | `P4A_COLAB_VSR_AND_FCPXML` | [`video-recreation-p4/SKILL.md`](../video-recreation-p4/SKILL.md) | ab_split_qc.py（16:9→9:16 片段级 AB 分屏与 L4 质检）+ cloud_pipeline.py Colab 超分/换音色 + build-fcpxml | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | `api_vision` GPT api 视觉审图 · primary（静态审图主力） / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `codex` GPT codex（点名）、`gemini_official_video` 官方 Gemini API（专责原生动态视频） | `gemini_relay_vision` | historical_9x16 必过三级漏斗：L4-0（本地 ffprobe/OpenCV 硬检）→ L4-1（api_vision · gpt-6.3-astra）→ L4-2（官方 gemini_official_video · gemini-4-hydrogen 强制 high+medium 去音频）；gemini-relay 已弃用 |
| **P4B** | `P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE` | [`video-recreation-p4/SKILL.md`](../video-recreation-p4/SKILL.md) | phase4-verify-master / phase4-confirm-master（人工签字不变，可选附验 P4A 产出的 qc_summary.json） | `api` GPT api · primary（默认） | `api` GPT api · primary（默认） | - | `codex` GPT codex（点名） | `gemini_relay_vision` | 仅做最终母带技术规格门禁与人工回看两步封板（gemini-relay 已弃用） |
| **fix** | （按需） | [`video-recreation-fix/SKILL.md`](../video-recreation-fix/SKILL.md) | batch_ops.py 定位与归位 | `api` GPT api · primary（默认） | `program` 本地确定性程序 | `gemini_agy` Gemini AGY 内部 / `api_vision` GPT api 视觉审图 · primary（静态审图主力） | `codex` GPT codex（点名）、`ext_gemini_desktop` Gemini 桌面端（外协） | `gemini_official_video`、`gemini_relay_vision` | 重绘后端三选一须先 ask_question；外协视觉诊断与静态复检统一走 GPT api 视觉通道（api_vision · gpt-6.3-astra，gemini-relay 已弃用），禁官方 Gemini API 审静态图；生图后端 `codex`/`local`/`flow` |
<!-- SOP:END -->

<!-- SOP:BEGIN trigger_routing -->
### SOP 触发词与按需路由索引（自动同步自 `sop/registry.yaml`）

| Skill | 角色 / 棒次 | 优先级 | 触发口令 | 说明 |
| :--- | :--- | :---: | :--- | :--- |
| [`video-recreation/SKILL.md`](SKILL.md) | 总控路由 | 10 | `视频复刻` / `复刻主控` / `主控开跑` | 超薄总控路由器 + 公共 scripts/ 宿主（按 phase-status 分发各棒，零跨棒通读） |
| [`video-recreation-p1/SKILL.md`](../video-recreation-p1/SKILL.md) | 主链主棒 / `P1` | 0 | `第一棒` / `P1` / `视频切分` / `出脚本和视频提示词` / `P1-窗1` / `P1-窗2` / `P1-窗3` / `P1-窗4` | 第一棒：切分/ASR、导演圣经路由锁模、微场次出词双盲审与合稿三表终检（按窗单卡 w1–w4） |
| [`video-recreation-p2/SKILL.md`](../video-recreation-p2/SKILL.md) | 主链主棒 / `P2` | 0 | `第二棒` / `P2` / `跑批次生图` / `做声线母本` / `Wave 1/2/3/4` | 第二棒：48kHz 声线母本、两阶 prototype-sheet 与生图三选一（codex/local/flow）分波出图双检 |
| [`video-recreation-p3/SKILL.md`](../video-recreation-p3/SKILL.md) | 主链主棒 / `P3` | 10 | `第三棒` / `P3` / `克隆台词` / `生成投喂手册` / `九项终检` / `第三棒LibTV` | 第三棒：--flow-only 解锁生视频、冷却窗并行心声/旁白与配乐、投喂手册与静态九项终检 |
| [`video-recreation-p4/SKILL.md`](../video-recreation-p4/SKILL.md) | 主链主棒 / `P4` | 10 | `第四棒` / `P4` / `P4-0` / `第四棒生视频` / `Veo/Omni生视频` / `Flow生视频` / `第四棒A/P4A` / `第四棒B/P4B` / `超分换音色` / `生成FCPXML` / `成片终检` / `封板` | 第四棒：P4-0 生视频入库、P4A 720p 代理定稿/原生 1K 直通与缺口超分/FCPXML、P4B 两步封板（60fps 按需加载） |
| [`video-recreation-fix/SKILL.md`](../video-recreation-fix/SKILL.md) | 按需专项 | 0 | `改图` / `单帧返修` / `某张图重画` / `转场重对齐` | 按需专项：定点改图、单帧返修与转场重对齐（改图前三选一：codex/local/flow） |
| [`flow-video-runner/SKILL.md`](../flow-video-runner/SKILL.md) | 执行器 / `P4` | 5 | `P4-0` / `Veo/Omni生视频` / `Flow生视频` / `Flow自动出片` / `Flow分波生视频` / `第四棒生视频` / `flow-video-runner` | P4-0 执行器：Flow 防限流单飞锁分波生视频（先 720p 代理定稿再 0 积分换原生 1080p） |
| [`flow-image-runner/SKILL.md`](../flow-image-runner/SKILL.md) | 执行器 / `P2` | 0 | `Flow生图` / `gflow生图` / `Flow自动生图` / `Flow 4x生图` / `Flow 1x生图` / `Nano Banana批量生图` / `Flow 4K放大` / `flow-image-runner` | P2 执行器：Flow Ultra 0 积分 4x 纯 1K 自动生图、双池路由与 4K 按需放大 |
| [`libtv-video-runner/SKILL.md`](../libtv-video-runner/SKILL.md) | 执行器 / `P3` | 5 | `LibTV生视频` / `LibTV生图` / `libtv出片` / `LibTV批量生视频` / `LibTV剧集出片` / `LibTV画布暂存` / `第三棒LibTV` / `libtv-video-runner` | 第三棒后置执行器：消费投喂总表执行 LibTV 0 积分画布暂存或分波出片并合流至原始生成视频 |
| [`video-prompt-writer/SKILL.md`](../video-prompt-writer/SKILL.md) | 参考库 / `P1` | 0 | （按需参考/内部调用） | P1 执笔参考：导演脚本、分镜头表、台词表、字幕与双轨视频提示词格式规范 |
| [`character-scene-style/SKILL.md`](../character-scene-style/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | P1/P2 参考：人物四维设计、场景规范、防同脸干净度与正式集九项交付结构 |
| [`voice-dubbing-studio/SKILL.md`](../voice-dubbing-studio/SKILL.md) | 扩展插件 | 0 | `精配音` / `零拉伸配音` / `配音流水线` / `声音模仿` / `视频配音` / `Colab配音` / `H200配音` / `第一集配音返修` / `译制精配音` / `口型对齐配音` / `voice-dubbing-studio` / `启动IndexTTS` / `启动Fish Speech` / `跑开源TTS` | 独立影视级零拉伸后期配音引擎（合并原 Colab 声音模仿与 V2.0 锁音色/Flow-190ms 口型对齐/盲听 HTML/DRT 交付，支持独立返修、复刻解耦与译制精配） |
| [`colab-ssh-rclone/SKILL.md`](../colab-ssh-rclone/SKILL.md) | 参考库 | 0 | `用Colab` / `SSH连Colab` / `跑云端算力` / `Colab直连G盘` / `colab-ssh-rclone` | 外部参考：Colab 云端算力双通道（零 SSH colab-av 优先 + rclone G 盘直连 + SSH 回退）与强释卡回收规范 |
| [`h3-chupian/SKILL.md`](../h3-chupian/SKILL.md) | 参考库 | 0 | `h3出片` / `H3出片` / `用H3生视频` / `故事板H3出片` / `MiniMax-H3出片` | 外部参考：故事板+人物图转 MiniMax-H3 Colab 出片（默认零 SSH）与抽帧质检 |
| [`image-style-reference/SKILL.md`](../image-style-reference/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | 外部参考：画风参考库查询与复用（S001–S144） |
| [`character-face-hair-reference/SKILL.md`](../character-face-hair-reference/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | 外部参考：人物骨相/发型参考库与 7 维公式（A001–A007 / B001–B024 / H001–H042） |
| [`flow-music-bgm/SKILL.md`](../flow-music-bgm/SKILL.md) | 扩展插件 | 0 | `生成BGM` / `生视频后配乐` / `做配乐` / `Flow Music配乐` / `自动配乐` / `给这一集配乐` / `批量生成BGM` / `出分轨BGM` / `flow-music-bgm` / `用fmusic生成` | 生视频后自动 BGM 配乐工作流（48kHz 无损 WAV 与 4 轨 Stems 分轨，可选与 P4A 并行） |
| [`colab-video-translate/SKILL.md`](../colab-video-translate/SKILL.md) | 扩展插件 | 0 | `翻译Skill` / `视频翻译` / `视频译制` / `外语视频翻译` / `译制配音` / `人声分离` / `伴奏分离` / `Demucs分离` / `Colab转写` / `提取字幕` / `批量朗读` / `音视频混音封装` / `colab-video-translate` / `colab-av` | 零 SSH Colab 视频翻译与音视频处理（人声伴奏分离、转写、字幕翻译校对、译制配音与本地零 GPU 混音，可选与 P4A 并行） |
| [`video-recreation-ext-collab/SKILL.md`](../video-recreation-ext-collab/SKILL.md) | 按需专项 | 0 | `外协复刻` / `零AGY复刻` / `近零额度复刻` / `ext_bridge` / `AI Studio写提示词` / `GPT审图` / `api审图` / `Gemini桌面端审图` / `历史片复刻` / `16:9转9:16` / `historical_9x16` / `16:9复刻16:9` / `video_eye` / `ab_split_qc` / `video-recreation-ext-collab` | 视频复刻 0agy 外协补充总纲（挂入现有 P1–P4/fix 主链路由，不另立平行路由；含通用 0agy 工具链 + 16:9→9:16 流派 --profile historical_9x16 + 16:9→16:9 流派预留空位） |
| [`anime-pipeline/SKILL.md`](../anime-pipeline/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：AI 动漫六步总控路由（S1–S6 与 B2，经 sop_route 索引） |
| [`anime-s1-script/CARD.md`](../anime-s1-script/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 S1 原视频生剧本与少儿科普分段编剧 |
| [`anime-s2-character/CARD.md`](../anime-s2-character/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 S2 角色生成与单集增量资产建库 |
| [`anime-s3-storyboard-jimeng/CARD.md`](../anime-s3-storyboard-jimeng/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 S3 剧本生黑白宫格故事板与即梦提示词 |
| [`anime-b2-jimeng-video/CARD.md`](../anime-b2-jimeng-video/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 B2 即梦画布生视频与回流验片拼接 |
| [`anime-b3-flow-video/CARD.md`](../anime-b3-flow-video/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 B3 Google Flow Omni 分段出片与物理硬切封板 |
| [`anime-s4-jimeng-to-h3/CARD.md`](../anime-s4-jimeng-to-h3/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 S4 即梦转 H3 作业打包 |
| [`anime-s5-drive-upload/CARD.md`](../anime-s5-drive-upload/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 S5 素材上传 Google Drive |
| [`anime-s6-colab-video/CARD.md`](../anime-s6-colab-video/CARD.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：动漫 S6 Colab H3 云端出片与验收 |
| [`ai-anime-series/SKILL.md`](../ai-anime-series/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：AI 动画单元剧旧版全流程工作流 |
| [`kids-science-script/SKILL.md`](../kids-science-script/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | 外部业务线：7-10 岁少儿 3 分钟互动科普动画编剧与一致性审计 |
| [`sop-add-skill/SKILL.md`](../sop-add-skill/SKILL.md) | 参考库 | 0 | （按需参考/内部调用） | 外部维护工具：视频复刻 SOP 新增 Skill 登记与冲突检查 |

**触发词重叠优先级与语义豁免**：
- `video-recreation-p4` vs `flow-video-runner`（`P4-0`、`Veo/Omni生视频`、`Flow生视频`、`第四棒生视频`）：priority (video-recreation-p4=10 > flow-video-runner=5) — 第四棒主棒含前置环节 P4-0 路由，实际执行委派给 flow-video-runner
- `video-recreation-p3` vs `libtv-video-runner`（`第三棒LibTV`）：priority (video-recreation-p3=10 > libtv-video-runner=5) — 第三棒收口按需衔接 LibTV 出片，主棒优先判定后再调 runner
- `video-recreation-p3` vs `flow-music-bgm`（`MusicFX 配乐词`、`配乐`、`做配乐`、`自动配乐`、`生视频后配乐`）：semantic_distinct — p3 仅在投喂手册写 MusicFX 配乐提示词；flow-music-bgm 负责生视频后实际生成 WAV/Stems 配乐（P4 试点）
<!-- SOP:END -->

<!-- SOP:BEGIN model_capabilities -->
### 模型角色绑定（自动同步自 `sop/models.yaml`）

| 模型角色 | 当前主力模型 | 显示名 | 备选模型 | 退役日 |
| :--- | :--- | :--- | :--- | :--- |
| `video.main` | `omni-1.2-flash` | Omni Flash 1.2 | `veo-lite` | - |
| `video.native_speech` | `omni-1.2-flash` | Omni Flash 1.2 | - | - |
| `video.ambient` | `veo-lite` | Veo 3.1 Lite | `veo-lite-lp` | - |
| `video.seedance` | `seedance-2.0` | 即梦 Seedance 2.0 | - | - |
| `image.character` | `nano3` | Nano Banana 3 | `nano2` | - |
| `image.normal` | `nano3` | Nano Banana 3 | `nano2` | - |
| `music.bgm` | `lyria-3.5` | Lyria 3.5 | - | - |

### 模型能力与退役日清单（自动同步自 `sop/models.yaml`）

> Flow 统一退役门禁日：**`2026-12-05`**（当日及之后由 `v41_batch_guards.py` 硬拦截）。

| 模型 ID | 显示名 | 类别 | 时长规则 | 参考图上限 | 预估/上限积分 | 原生音画 | 退役日 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `omni-1.2-flash` | Omni Flash 1.2 | `omni_12` | 3.0–10.0s (付费 ≤15.0s) | r2v ≤7 | 20 / 40 | 是 | - |
| `omni-flash` | Omni Flash 1.1 | `omni_11` | 4s/6s/8s/10s | r2v ≤7 | 20 / 40 | - | `2026-12-05` |
| `veo-lite` | Veo 3.1 Lite | `veo_lite` | 4s/6s/8s | r2v ≤3 | 10 / 20 | - | - |
| `veo-lite-lp` | Veo 3.1 Lite LP | `veo_lite` | 4s/6s/8s | r2v ≤3 | 10 / 20 | - | - |
| `veo-fast` | Veo 3.1 Fast | `veo_fast` | 4s/6s/8s | r2v ≤3 | 20 / 35 | - | `2026-12-05` |
| `veo-quality` | Veo 3.1 Quality | `veo_qual` | 4s/6s/8s | 禁 Ingredients (0) | 100 / 120 | - | `2026-12-05` |
| `seedance-2.0` | 即梦 Seedance 2.0 | `seedance` | - | - | - | 是 | - |
| `nano3` | Nano Banana 3 | `image` | - | ≤14 | - | - | - |
| `nano2` | Nano Banana 2.1 | `image` | - | ≤10 | - | - | - |
| `nano2-lite` | Nano Banana 2 Lite | `image` | - | ≤3 | - | - | - |
| `nano-pro` | Nano Banana Pro | `image` | - | ≤10 | - | - | `2026-12-22` |
| `lyria-3.5` | Lyria 3.5 | `music` | - | - | - | - | - |
<!-- SOP:END -->
