# V4.7+ 模型实力基线、三核分层定岗、三通道编排与哈希防伪契约

> 本文件仅在需要核查模型精确 ID、跨模型分工、三通道编排边界或防伪工程死律时**按需查阅**；各棒具体作业步骤已独立拆入 `video-recreation-p1` / `p2` / `p3` / `p4` / `fix`。

## 1. 现有可用模型实力排列与三核分层机制

> **三核省额度分工（三层分流以 `sop/channels.yaml` 为唯一事实源）**：**L1 本地程序**先跑一切可复用脚本/CLI；**池 A（Google Gemini）** 垄断全部原生多模态看图理解、看图写词与视觉双检（外协写词走 AI Studio 或历史流派官方视频，静态审图走 GPT `api_vision`）；**GPT 双通道**（默认 `api`（primary） · `gpt-6.3-astra` 经 `tools/openai_api_guard`，点名切 `codex` · `gpt-6.2-sol` via `codex_sol_bridge`）接管提示词定稿后的合稿三表、批次调度、交付核验与后期 FCPXML/门禁全链路中程序做不了的部分；**池 B（Anthropic）** 退居高敏跨厂商异源复核备选，不占常规配额。

| 梯队 | 模型系列（精确通道 / ID 档位） | 配额池 | 实测定位 | 视觉 | 生产线角色 |
| :---: | :--- | :---: | :--- | :---: | :--- |
| **T0** | **`Gemini 4 Neon`** (`gemini-4-neon-{low,medium,high,xhigh}`) | 池 A | 原生多模态旗舰，~110 tok/s | ✅ | W2 导演圣经锁模（`high`/复杂升 `xhigh`）、W2 Stage A 母图出词（`high`）、W3 微场次双轨出词（刀刃块 `high` / 常规块 `medium`）、W2/W3 独立视觉盲审（`xhigh`）、P2 持图双检与改图视觉（`high`） |
| **T0** | **`GPT-6.3-Astra` / `GPT-6.2-Sol`**（默认 `api`（primary） · `gpt-6.3-astra`；点名 `codex` · `gpt-6.2-sol` via `codex_sol_bridge`） | GPT 双通道 | `api` 走 openai-compatible-gateway 私有配置共享并发池（单工作区可配置并发预算）；`codex` 桌面端 `0.171+`，同线程 ~95% Cache | 辅 | **提示词定稿后程序之外的主力**：W4 合稿三表与门禁、P2 非审图调度（声线/`plan-batches`/归位）、P3 整棒、P4-0/P4A/P4B 整棒、fix 定位与归位（不任看图出词与视觉盲审） |
| **T0** | **`Gemini 4 Carbon`** (`gemini-4-carbon-{low,medium,high}`) | 池 A | 重型长程 | ✅ | **按需会诊兜底**（仅极端跨集冲突/连续打回卡死），不入常态 |
| **T1** | **`Gemini 4 Hydrogen`** (`gemini-4-hydrogen-{low,medium,high,xhigh}`) | 池 A | ~198 tok/s，全面接替退役 3.8 Flash | ✅ | Root/W1 轻量路由与 AGY 独占工具中继（`medium`）；不再承担审图/视觉双检 |
| **T1** | **`Claude Sonnet 5.5` / `Opus 5.5`** (`claude-{sonnet,opus}-5-5-*`) | 池 B | 异构跨厂商视觉/文本备选 | ✅ | 退居按需高敏跨厂商视觉复核（如 P2 疑难画风复核用 `sonnet-5-5-high`），不占常态主线 |
| **T2** | **`Orchestrator`** (`gemini-pro-orchestrator{-neon,,-argon}`) | 池 A | 单窗接力预设 | ✅ | 仅作单窗可选预设，**不作双盲审显式 `author/inspector_agent` ID** |
| **T3** | **`Gemini 4 Argon`** / **`Gemini 3.8 Flash`** | 池 A | 性价比倒挂 / 即将退役 | ✅ | **正式淘汰/停用**，原岗位由 `Gemini 4 Hydrogen` 替代 |
| **T4** | **`GPT-OSS 120B`** (`gpt-oss-120b-medium`) | 池 B | 纯文本 MoE（旧池） | ❌ | **严禁分派看图/审图任务**，不入主线（与桌面端 `gpt-6.2-sol` 区分） |

## 2. 三通道编排硬边界

1. **GPT 双通道（提示词定稿后，程序先跑之后的主力；默认 `api`（primary），点名切 `codex_sol_bridge` MCP）**：
   - `api`：经 `tools/openai_api_guard` 调 `gpt-6.3-astra`（私有配置共享并发池与单工作区预算，429 退避；gemini-relay 已正式弃用）；`codex`：经全局 [`codex-sol-commander`](file:///~/.gemini/config/skills/codex-sol-commander/SKILL.md) 调度 `gpt-6.2-sol`（`codex_sol_doctor` → `brief_file` → `codex_sol_run` → `codex_sol_reply`），严禁手拼 `codex exec`。
   - **沙箱与 AGY 独占工具中继**：纯写盘用 `sandbox="workspace-write"`；执行本机 `batch_ops.py` / Colab / Flow / LibTV 联网 CLI 用 `sandbox="danger-full-access"`；涉及 Antigravity 独占工具（`codex_image_bridge`、`image-generator`、`gflow` MCP、`libtv` MCP）由 Root/AGY 轻量路由（`gemini-4-hydrogen-medium` / `flash`）代跑单步并落盘结果，涉及视觉审图则派发独立 `gemini-4-neon-high`（P1 盲审 `gemini-4-neon-xhigh`）落盘，再经 `codex_sol_reply` 交回同集 `thread_id` 续跑。
2. **精益单席位 / 分片 `swarm`（原生多模态出词与视觉审校通道）**：精确指定 `gemini-4-neon-{medium,high,xhigh}` / `gemini-4-hydrogen-medium` / `claude-sonnet-5-5-high` 使用 `swarm(action="add", model="<精确ID>", tasks=[...])`；产物 100% 落盘，留言板 `≤ 3 行`，验收即 `swarm(action="kill")` 释放。
3. **原生 `invoke_subagent` / `run_workflow`（本地生图硬边界）**：`swarm` worker 工具集不含 `invoke_subagent` / `generate_image`，因此**第二棒及定点改图选 `local` 后端时，调用 `image-generator` 的总管与生图包工头必须通过 `invoke_subagent` 或 `run_workflow` 拉起**（严禁放进 `swarm` worker）。

## 3. `stamp-visual-audit` 异源哈希防伪契约
<!-- anchor: audit_hash_contract -->

盲审记录与第二棒批次通过回执强制核验五项硬标准：
1. `author_agent != inspector_agent`（W2/W3 默认同池跨档异源：`gemini-4-neon-high/medium` vs `gemini-4-neon-xhigh`，高敏可切池 B `claude-sonnet-5-5-high`；P2 `codex` / `google_flow` / `local` 生图 vs `gemini-4-neon-high`）；
2. **禁自动编造默认 `run_id`**：必须显式传入真实 `author_run_id != inspector_run_id`；
3. **100% 覆盖清单全部单元**（漏审任一单元立即非零退出阻断）；
4. 实时锁死 **`prompt_sha256`** 与 **`refs_sha256`**；
5. **自动失效铁律**：修改任一提示词或替换任一参考图后，旧回执哈希失配自动失效，必须重审盖戳。

## 4. 防上下文膨胀与并发限流四条工程死律

1. **一窗一新实例 + 按棒按窗单卡加载**：全新空白上下文启动，首步跑 `phase-status`，只读本棒/本窗单份独立 Skill/子卡，严禁跨棒通读与向旧主管续命。
2. **科学步数预算**：微主管目标 `12–18 步`（硬熔断 `≤ 28 步`）；一线工兵单次专注 1 微场次或 1 批次（`≤ 25 步`），回传 `≤ 5 行`。
3. **并发配额原子预占与幂等核销**：第二棒单窗弹性并窗 `≤ 54` 基础单元（预留 10% 缓冲 `≤ 60` 次），每次生图/重绘前必调 `quota-reserve`、返回后必按 `reservation_id` 调 `quota-reconcile`，触及 `60` 次或任一 429 触发跨窗全局冷却即硬阻断。
4. **全四棒 `phase-status` 与两步人工封板实时复验**：v3 模式 `W1_COLAB_TRANSNET_SPLIT` → `W2_OPUS_BIBLE_AND_MODEL_LOCK` → `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` → `W4_MERGE_TABLES_AND_ALIGNMENT`（非 v3：`P1_A_CUT_AND_BIBLE` → `P1_B_SCENE_DIRECT_WRITE`）→ `P2_WAVE_GENERATION`（非 v3：`P2_PLAN_BATCHES` → `P2_RUN_BATCHES`）→ `P3_DELIVERY_VERIFY` → `WAIT_HUMAN_VIDEO_DROP`（P4-0）→ `P4A_COLAB_VSR_AND_FCPXML` → `P4B_MASTER_VERIFY` → `WAIT_HUMAN_MASTER_REVIEW` → `ALL_DONE`（仅剪辑师跑完 `phase4-confirm-master` 且每次恢复实时复验母带物理存在、`confirmed_master_sha256` 一致才置 `ALL_DONE`）。
