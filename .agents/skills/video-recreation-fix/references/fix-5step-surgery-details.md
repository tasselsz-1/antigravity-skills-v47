# 定点改图与单帧返修 5 步手术执行细则（迁自 video-recreation-fix/SKILL.md）

> 本文件逐字保留原 ideo-recreation-fix/SKILL.md 的全部场景与 5 步手术细则，供外协方/视觉工兵按需引用；通道默认口径统一以 sop/channels.yaml 为准（定位/归位默认 pi，点名切 codex）。AGY 路由层只读派单卡 SKILL.md。

> **零冗余隔离、后端三选一与遇错即停铁律**：
> 1. 常规“第一棒～第四棒”流水线中不触发本 Skill；仅当用户提出明确改图/返修/转场重对齐意见时触发。**开工前若用户未指明生图后端，Root 必须先调用 `ask_question` 让用户三选一：`codex`（本机桌面端 Codex 独立子代理 `codex_image_bridge` MCP，省 Gemini 额度，支持整张重绘与单镜 `resume` 像素微调）、`local`（Antigravity 本地内置 `image-generator`）或 `flow`（Google Flow 0 积分 4x 纯 1K 自动生图 `flow-image-runner`）**，确认 `IMAGE_BACKEND=codex|local|flow` 后按岗位接力闭环：**非看图编排与收口（步骤 1 定位问题单元、步骤 5 `contact` / `finalize` / `organize` 归位收口）**默认交由 **GPT api（`gpt-6.3-astra`，经 `tools/openai_api_guard`，私有配置共享并发池与单工作区预算；用户点名才切 `codex_sol_bridge` / `gpt-6.2-sol`）** 承接；**视觉看图环节（步骤 2 视觉诊断并覆写 5 槽位英文词、步骤 4 异源 1K 复检与 `stamp-visual-audit`）**保留 **Gemini 原生多模态**（池 A `gemini-4-neon-high`，步骤 4 若同步对步骤 2 `gemini-4-neon-high` 改词执行 `stamp-visual-audit` 则复检盖戳改派独立 `gemini-4-neon-xhigh`；高难度画风复核派池 B `claude-sonnet-5-5-high`，单工兵 `≤ 25 步`）；**步骤 3 三选一重绘**中涉及 AGY 独占工具（`codex_image_bridge` MCP 或 `local` `image-generator`）由 Root/AGY 轻量路由中继执行并落盘后交回。
> 2. **Root 与 Codex 严守“绝对零看图” + 派单必读契约**：派单首行显式传入本卡路径并要求开工首步先 `read_file`；看错图、源帧、参考图及新生成图一律交给步骤 2/4 视觉工兵（池 A `gemini-4-neon-high` / 改词盲审盖戳 `gemini-4-neon-xhigh`，高难度画风复核派池 B `claude-sonnet-5-5-high`，单工兵 `≤ 25 步`，必附读 [`image-generation-quality.md`](../../../rules/image-generation-quality.md) 分类补救铁律；改 Stage A 母图或朝向锁定按需附读 [`character-scene-style`](../../character-scene-style/SKILL.md)）；`local` 调 `image-generator` 必须由 Root/AGY 经 `invoke_subagent` / `run_workflow`（`model="flash"` 通道，严禁放进 `swarm` worker）派发且加单次调用硬锁。
> 3. 遇 `quota-reserve` / `quota-reconcile` 429 冷却 / `prototype-sheet` / `stamp-visual-audit` / `finalize` 非零退出一律原地停机上报，严禁私自绕行。

---

## 一、三大高频场景与级联门禁提醒

1. **单帧或多帧分镜图返修**：如“某段首帧眼神不对”“某尾帧手部多指”。
2. **相邻镜头转场重对齐（上镜尾帧 ↔ 下镜首帧）**：先固定或修好上镜尾帧，再将其作为参考锚点锁定下镜首帧的机位角度、站位、动势终点与光影方向。
3. **Stage A 角色母图（`_肖像.png` / `_主体.png`）或场景母图返修**：
   - 修改 `Wave 1` `_肖像.png` 必重过 `#FFFFFF` 纯白底像素门禁与 **`prototype-sheet --stage wave1`**（2 列核验表）后方解锁 `Wave 2` `_主体.png`；
   - 修改 `_肖像.png` 或 `_主体.png` 归位后，必须重过 **`prototype-sheet --stage wave2`**（3 列一致性总表）并立即运行 **`batch_ops.py build-char-sheets --work-dir "<中间文件/在制工作区/第NN集>"`** 按最新母图 SHA 自动重拼刷新 `角色合集缓存/合集_*.png`，方放行下游引用分镜；是否联动重跑下游分镜严格遵照用户指定范围。

---

## 二、定点改图 5 步手术闭环

### 步骤 1：纯文本精准定位目标单元（程序先跑 → GPT 默认 `api`（primary） 承接 · 不读大图）
<!-- anchor: surgery_5step -->
由 GPT 双通道（默认 `api`（primary） · `gpt-6.3-astra` 经 `openai_api_guard`；点名切 `codex` · `gpt-6.2-sol` via `codex_sol_bridge`，复用同集 `thread_id`，写盘 `workspace-write`，本机 CLI 用 `danger-full-access`；见 `sop/channels.yaml`）检索 `<在制工作区/第NN集>/生成批次/批次XX/jobs.json`、`单元XX_<unit_id>/完整提示词.txt`（备选 `待生图帧清单.json` / `文件归位清单.json`），提取 4 项关键路径：`<batch_dir>` 与 `<unit_id>`、净参考源帧 `ref_clean_frames/seg_XX_shot_YY_first_净参考.jpg`（及原片源帧）、`image_refs` 列表、当前待修错图路径与原 5 槽位英文词，交回给步骤 2 视觉工兵。

### 步骤 2：Gemini 原生多模态视觉工兵诊断并覆写 5 槽位英文词（池 A `gemini-4-neon-high` / 复核池 B `claude-sonnet-5-5-high` · 单工兵 `≤ 25 步`）
<!-- anchor: surgery_5step -->
- 视觉工兵对比【源帧 + Stage A 母图 + 当前错图 + 用户意见】诊断缺陷（俯仰角偏移、盯镜头摆拍、手部穿模、非 `#FFFFFF` 白底、场景时态冲突或净空三禁等）；
- 严守分镜帧 **Gemini 5 槽位英文格式 + 三槽位硬锁**（`Image 1 = 净源帧`、`Image 2 = 同状态场景母图/尾帧同段首帧` 严禁被人物挤占、`Image 3 = 单人无底母图或角色合集缓存/合集_*.png`），覆写 `<batch_dir>/单元XX_<unit_id>/完整提示词.txt` 并同步更新 `jobs.json`（及 `待生图帧清单.json` 对应单元）。
- **哈希自动失效**：改词或换图后 `prompt_sha256` / `refs_sha256` 变更，旧审核回执自动失效，步骤 4 必须重新双检盖戳。

### 步骤 3：三选一重绘与落盘（`codex` / `local` / `flow` · AGY 独占工具由 Root/AGY 轻量路由中继后交回）
<!-- anchor: surgery_5step -->
1. 原子预占额度获取 `reservation_id`（触及 `60` 次上限或跨窗全局 429 冷却即停机）：
   ```powershell
   python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py quota-reserve --work-dir "<中间文件/在制工作区/第NN集>" --unit "<unit_id>" --kind remedy
   ```
2. **`local` 通道（AGY 独占中继）**：由 Root/AGY 经 `invoke_subagent` / `run_workflow`（`model="flash"` 通道，仍严禁进 `swarm` worker）派生图工兵，原样传 `image_refs`、原画幅与更新后的英文词调 `image-generator`——**外层指令开头必加单次硬锁**：
   > `CRITICAL EXECUTION LIMIT: Call generate_image AT MOST ONCE (1 single call). Do NOT inspect, critique, edit, or regenerate after receiving an image, and do NOT auto-retry on EOF/empty/429 errors — immediately return either the saved image path or the exact error message.`
3. 返回后按 `reservation_id` 幂等核销并落盘 `save-unit`（Stage A 返修紧接重跑对应 `prototype-sheet --stage wave1` 或 `--stage wave2`），随后交回步骤 4/5：
   ```powershell
   python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py quota-reconcile --work-dir "<中间文件/在制工作区/第NN集>" --reservation-id "<reservation_id>" --outcome ok
   python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py save-unit --jobs-file "<所属批次目录/jobs.json>" --unit "<unit_id>" --tool-png "<image-generator生成的临时图片路径>"
   ```
4. **⚡ Codex 独立子代理通道改图（`IMAGE_BACKEND=codex`，AGY 独占中继，替代 1–3）**：由 Root/AGY 轻量路由调用 `codex_image_bridge` MCP 执行并落盘后交回步骤 4–5：
   - **整张改词重绘（场景问题 / 构图动作大改 / 纯噪点原词重绘）**：步骤 2 覆写 `完整提示词.txt` 与 `jobs.json` 后，调 **`codex_generate_unit(jobs_file, unit)`**，拉起全新独立隔离 `codex exec` 进程按最新文件重出并自动执行 V4.7 `save-unit`；
   - **像素级单镜连续微调（仅修小局部、保持画面其余区域不动）**：调 **`codex_generate_unit(jobs_file, unit, resume_last_for_unit=true, edit_instruction="<精准修改指令>")`**（或显式传该镜专属 `resume_thread_id`，底层走官方 `codex exec resume`，绝不跨镜共用线程）精修 1 次并自动 `save-unit`；随后照常进入步骤 4–5 独立异源复检与 `finalize` 归位。
5. **🌐 Google Flow 通道单镜重绘（当 `IMAGE_BACKEND=flow` 时，替代 1–3）**：
   - 步骤 2 覆写 `完整提示词.txt` 与 `jobs.json` 后，按 [`flow-automation.md`](../../../rules/flow-automation.md)（全局单飞锁 + 合并 10m `≤ 8` token + **零自动重试**）运行 `flow_image_runner.py` 单镜重绘：复刻批次用 `plan --work-dir "<所属批次目录/flow_work>" --adapter video-recreation-p2 --jobs-file "<所属批次目录/jobs.json>" --fallback-policy auto` 与 `run --work-dir "<所属批次目录/flow_work>" --jobs "<unit_id>"`（独立任务用 `--adapter generic`），默认 `4x` 纯 1K 原生交付；
   - 由独立异源视觉工兵从 2×2 候选图中择优写回 `pick_index` 后运行 `qc-prep --work-dir "<所属批次目录/flow_work>" --apply-qc-result "<qc_result.json>"` 自动触发 `batch_ops.py save-unit` 落盘（`author_agent="google_flow"` 与审图员严格异源），随后照常进入步骤 4–5 复检与 `finalize` 归位。

### 步骤 4：Gemini 原生多模态异源 1K 复检与显式 `run_id` 重绑哈希（单工兵 `≤ 25 步`）
<!-- anchor: surgery_5step -->
- 派独立异源视觉工兵（池 A `gemini-4-neon-high`；若同步对步骤 2 `gemini-4-neon-high` 改词执行 `stamp-visual-audit` 则改派独立 `gemini-4-neon-xhigh`，或高难度画风复核池 B `claude-sonnet-5-5-high`，保证真实 `inspector_run_id != author_run_id` 且 `inspector_agent != author_agent`）核验修复结果且无新缺陷；
- 首轮仍有微瑕允许经 `quota-reserve` + `quota-reconcile` **最多再补救 1 次**（仍不合格立即停机上报）；合格后写入 `>= 12` 字独立具体审图理由、最新 `prompt_sha256`、`refs_sha256` 与显式 `inspector_run_id` 至 `<batch_dir>/result.json`（及 `批次审核结论.json`），同步运行 `stamp-visual-audit` 更新清单哈希戳。

### 步骤 5：刷新接触表 + `finalize` 原地覆盖归位 + 极简回传（程序先跑 → GPT 默认 `api`（primary） 承接）
<!-- anchor: surgery_5step -->
由 GPT 双通道（默认 `api`（primary）；点名切 `codex` · `gpt-6.2-sol` via `codex_sol_bridge`，复用同集 `thread_id`，写盘 `workspace-write`，本机 CLI 用 `danger-full-access`）执行 `contact` / `finalize` / `organize` 归位收口：

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py contact --batch-dir "<所属批次目录>"
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py finalize --batch-dir "<所属批次目录>"
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py organize --project-root "<项目根目录>" --episode "第NN集"
```

向 Root 回传 **`≤ 5 行`** 极简摘要（已修复单元、核心改词点、正式交付图与接触表链接）后结束收口。
