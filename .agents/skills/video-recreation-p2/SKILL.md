---
name: video-recreation-p2
description: "视频复刻第二棒：48kHz声线母本、分波物化、三路生图(codex/local/flow)与双检归位。触发：「第二棒」「P2」「跑批次生图」「做声线母本」「Wave 1/2/3/4」。"
---

# 视频复刻 · 第二棒专属总控（P2 · V4.7）

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **🛑 遇错即停铁律**：前置 `verify-script-alignment` 未过、Colab `VoxCPM 2` 合成异常、`voice-audit` 报错、`quota-reserve` 触及 `60` 次上限或 `quota-reconcile` 写入跨窗口全局 429 冷却阻断、`prototype-sheet` / `check_white_background` 报错、持图双检打回 1 次后仍未过，或 `finalize` 哈希/反伪造拦截报错时，**一律原地停机保留现场上报，严禁野脚本、篡改校验、伪造批量通过或跳步**。

## 一、起手状态检查与生图后端三选一硬闸门
<!-- anchor: redlines -->

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第NN集>"
```
> 对应状态：`P2_WAVE_GENERATION`（非 v3：`P2_PLAN_BATCHES` / `P2_RUN_BATCHES`）。

- **🎛️ 生图后端三选一硬闸门（必守）**：进入任何生图波次（`Wave 1..4`）前，若用户未明确指定且派单未显式携带 `IMAGE_BACKEND=codex|local|flow`，**主会话必须先调 `ask_question` 让用户三选一**（`codex` / `local` / `flow`），严禁私自默认；同批严禁混用。
- **硬红线**：声音复刻**禁用本地 GPU**（默认走 Colab 云端 `VoxCPM 2` 原生 `48000Hz`）；`local`（`image-generator` 单次硬锁，严禁进 `swarm` worker）与 `codex`（`codex_image_bridge` MCP）由 AGY 经 `agy_exclusive` 单步中继；`author ≠ inspector`；禁水印；严禁用官方 Gemini API 审图；GPT API（`https://api.openai.com/v1` · `gpt-6.3-astra`，经 `tools/openai_api_guard`）私有配置共享并发池与单工作区预算；gemini-relay 已正式弃用，严禁新路由；根主控不看图。
- **平台边界、三路生图展开与旧调度细则（供外协/执行工兵引用，AGY 不读）**：[`references/p2-backend-and-dispatch-details.md`](./references/p2-backend-and-dispatch-details.md)

## 二、按环节派单卡（声线母本 → 分波生图 → 双检归位）

### p2.voice（已解耦·可选）48kHz声线母本与批准清单
<!-- anchor: stage_dispatch -->
- **视音解耦说明（ADR-0011）**：第二棒聚焦纯视觉生图，声线母本与整集配音已独立归口至 [`voice-dubbing-studio`](../voice-dubbing-studio/SKILL.md)（按 `governance/contracts/voice-dubbing.yaml` 契约并行/后置执行，不再阻塞 P2/P3）。仅旧流程 `legacy` 兼容时仍可按下方命令执行：
- 输入：`角色改名与音色映射.json`、`style_and_cast.json`
- 执行方：`api`（standard，经 `tools/openai_api_guard`）/ `program`（ext）；点名切 `codex`（`codex_sol_reply` 复用同集 `thread_id`）；声音合成严禁本地 GPU
- 派单命令：`python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py build-voice-colab --project-root "<项目根目录>" --episode "第NN集" --stage voice-ref`
- 回收产物：`分集/{ep}/声线/*_声线参考.wav`（`48000Hz Mono pcm_s16le`、`2–3s` 说话+心声双母本）、`声线母本批准清单.json`
- AGY 门禁：`batch_ops.py voice-audit --project-root "<项目根目录>" --episode "第NN集"`、Colab `colab stop`（`Active assignments: 0`），非零即停上报
- 细则：[`references/stage-voice-and-stage-a.md`](./references/stage-voice-and-stage-a.md)（供外协方 prompt 引用，AGY 不读）

### p2.waves `plan-batches` 分波物化与 `Wave 1–4` 机械生图
- 输入：第一棒过审 `待生图帧清单.json`、`style_and_cast.json`、`ref_clean_frames/`、已确认 `IMAGE_BACKEND=codex|local|flow`
- 执行方：`api`（standard）/ `program`（ext）；点名切 `codex`；`local`/`codex` 生图单步走 `agy_exclusive`（`local` 仅经 `invoke_subagent`/`run_workflow`，严禁进 `swarm`），`flow` 走 `program`
- 派单命令：`batch_ops.py plan-batches --work-dir "<EP>"`（严禁野脚本，弹性并窗 `≤ 54`；原生跳过 `reuse_prev_end: true` 链式零成本复用单元并保留星形 `camera_anchor_path` Hop=1 绑定）→ 按后端执行：`flow` 跑 `flow_image_runner.py plan|run --adapter video-recreation-p2`、`codex` 调 `codex_generate_batch`、`local` 跑 `batch_ops.py quota-reserve` → `image-generator`（单次硬锁）→ `quota-reconcile` → `save-unit`；Stage A 完成后跑 `batch_ops.py prototype-sheet --stage wave1|wave2` 与 `build-char-sheets`
- 回收产物：`生成批次/*/jobs.json`、两阶核验表 `人物肖像二列核验表_wave1.jpg` / `人物原型三列对照表_wave2.jpg`、`角色合集缓存/合集_*.png`、各波待审图
- AGY 门禁：`historical_9x16` 跳过 Wave 1/2 白底人物卡与 `prototype-sheet`，按 [`历史 P2 卡`](../video-recreation-ext-collab/references/profile-16x9-to-9x16-p2.md) 重绘首尾帧。常规流程检查开工前 `ask_question` 三选一、`quota-reserve`（`≤ 60` 次 + 429 冷却锁）、`#FFFFFF` 纯白底门禁、`prototype-sheet --stage wave1|wave2` 两阶解锁，非零即停上报
- 细则：[`references/stage-voice-and-stage-a.md`](./references/stage-voice-and-stage-a.md) · [`references/stage-batch-gen-and-qc.md`](./references/stage-batch-gen-and-qc.md)；0agy 16:9→9:16 补肖像去平光与首尾锚定链式定稿（`profile-16x9-to-9x16-p2.md`，16:9→16:9 留空）

### p2.qc 异源持图双检、补救与 `finalize` 归位
- 输入：`生成批次/*/jobs.json`、候选图/接触表、`ref_clean_frames/`
- 执行方：审图 `gemini_agy`（standard）/ `api_vision`（ext 主力 `gpt-6.3-astra`），备选 `ext_gemini_desktop`，**禁 `gemini_official_video` 与已弃用 `gemini_relay_vision`**；归位 `program` / `api`（点名切 `codex`）
- 派单命令：外协跑 `ext_bridge.py run-p2-qc --episode-dir "<EP>" --batch "<批次>" --round 1|2 --qc-backend openai_api`（跨批次自动首位注入共享 `[ANCHOR]` 星形锚点比对条；或 `pack-p2-qc` / `apply-p2-qc` / `extract-fallback`）与 `ext_bridge.py audit-chain-seams`；Flow 选优回调 `flow_image_runner.py qc-prep --apply-qc-result`；本地收口跑 `batch_ops.py contact` → `finalize` → `organize`（原生零成本物化 `reuse_prev_end` 并强检链式相邻首尾帧 `sha256` 一致性，失配即阻断 `PHASE2_ORGANIZE_CHAIN_SEAM_FAIL`）
- 回收产物：`当前制作审核分类.json`、`生成批次/*/finalize_receipt.json`、`分集/{ep}/人物/`、`分集/{ep}/首尾及关键帧/`
- AGY 门禁：`historical_9x16` 走 `hist-qc-frames`，首尾帧全 PASS 放行。常规流程检查 `author ≠ inspector`、显式 `run_id`、最多补救 1 次、`batch_ops.py finalize` 反伪造归位、`organize`、`phase-status` 推进至 `P3_DELIVERY_VERIFY` 后回传 `≤ 15 行` 交接 `video-recreation-p3`，非零即停上报
- 细则：[`references/stage-batch-gen-and-qc.md`](./references/stage-batch-gen-and-qc.md)；0agy 16:9→9:16 补 `ext_bridge.py hist-qc-frames` 静态多图门禁（`profile-16x9-to-9x16-p2.md`）

<!-- SOP:BEGIN stage_p2 -->
### P2 阶段 SOP 登记速查（V4.9 · 自动同步自 `sop/*.yaml`）

| 字段 | 自动登记值 |
| :--- | :--- |
| **SOP 版本** | `V4.9` |
| **合法状态枚举** | `P2_PLAN_BATCHES` / `P2_RUN_BATCHES` / `P2_WAVE_GENERATION` |
| **触发词** | `第二棒` / `P2` / `跑批次生图` / `做声线母本` / `Wave 1/2/3/4` |
| **核心常量** | `window_base_units=50` · `window_remedy_reserve=10` · `window_hard_cap_calls=60` · `window_batch_max_units=6` · `window_elastic_max_units=54` · `flow_429_penalty_calls=88` |
| **绑定模型角色** | `image.character` → `nano3`（Nano Banana 3） |
| **关联调用 Skill** | [`flow-image-runner/SKILL.md`](../flow-image-runner/SKILL.md)、[`character-scene-style/SKILL.md`](../character-scene-style/SKILL.md) |
| **上游输入（consumes）** | `中间文件/原片分析/{ep}/cuts.csv`、`中间文件/在制工作区/{ep}/待生图帧清单.json`、`中间文件/在制工作区/{ep}/style_and_cast.json` |
| **核心产出（produces）** | `中间文件/在制工作区/{ep}/当前制作审核分类.json`、`中间文件/在制工作区/{ep}/生成批次/*/jobs.json`、`中间文件/在制工作区/{ep}/生成批次/*/finalize_receipt.json` |
<!-- SOP:END -->
