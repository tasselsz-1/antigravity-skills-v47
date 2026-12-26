---
name: video-recreation-fix
description: "视频复刻定点返修：单帧改图、Stage A母图修改与相邻镜头转场重对齐。触发：「改图」「单帧返修」「某张图重画」「转场重对齐」。"
---

# 视频复刻 · 定点改图与单帧返修专属流程（V4.7）

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。


> **🛑 硬红线（后端三选一 / 异源双检 / 遇错即停）**：
> - 仅用户明确提出改图、单帧返修、Stage A 母图修改或转场重对齐时触发；**开工前若未指定生图后端，Root 必须先调用 `ask_question` 让用户三选一（`codex` / `local` / `flow`）**，严禁私自默认。
> - 通道严格对齐 `sop/channels.yaml`（定位/归位程序先跑 → 默认 `api` / ext `program`，点名切 `codex`；视觉诊断与复检默认 `gemini_agy` / ext `api_vision`，备选 `ext_gemini_desktop`，**禁 `gemini_official_video` 与已弃用 `gemini_relay_vision`**；GPT API 私有配置共享并发池与单工作区预算）。
> - `local`（`image-generator` 单次硬锁，严禁进 `swarm`）与 `codex`（`codex_image_bridge` MCP）由 AGY 经 `agy_exclusive` 单步中继；`author ≠ inspector`；禁水印；根主控严禁看图；遇门禁非零即停上报。

## 派单卡

### vr.fix 定点改图、单帧返修与转场重对齐（5 步手术闭环）
<!-- anchor: dispatch_card -->
- 输入：`生成批次/批次XX/jobs.json`、`ref_clean_frames/`、当前待修错图、用户返修意见、已确认 `IMAGE_BACKEND=codex|local|flow`
- 执行方：步骤 1 定位 & 步骤 5 归位：`api`（standard，经 `tools/openai_api_guard`）/ `program`（ext），点名切 `codex`；步骤 2 视觉诊断 & 步骤 4 异源复检：`gemini_agy`（standard）/ `api_vision`（ext 主力 `gpt-6.3-astra`，备选 `ext_gemini_desktop`，禁 `gemini_official_video` 与已弃用 `gemini_relay_vision`）；步骤 3 重绘：`codex`/`local` 走 `agy_exclusive`，`flow` 走 `program`
- 派单命令：
  1. 定位目标单元（纯文本不读图）：检索 `jobs.json` / `完整提示词.txt` 提取 `<batch_dir>`、`<unit_id>`、净源帧与 `image_refs`
  2. 视觉诊断覆写 5 槽位英文词（`Image 1 = 净源帧`、`Image 2` 场景/首帧、`Image 3` 角色/合集图），自动失效旧哈希
  3. 三选一重绘：`local` 跑 `batch_ops.py quota-reserve --kind remedy` → `image-generator` 单次硬锁 → `quota-reconcile` → `save-unit`；`codex` 调 `codex_generate_unit`（支持 `resume_last_for_unit=true` 局部精修）；`flow` 跑 `flow_image_runner.py plan|run --jobs <unit_id>` → 选优 `qc-prep --apply-qc-result`
  4. 独立异源 1K 复检（`inspector_run_id != author_run_id`，最多再补救 1 次）→ 写 `result.json` + `batch_ops.py stamp-visual-audit`
  5. 归位收口：`batch_ops.py contact --batch-dir "<批次>"` → `finalize --batch-dir "<批次>"` → `organize --project-root "<项目根目录>" --episode "第NN集"`
- 回收产物：更新后的 `jobs.json`、`完整提示词.txt`、复检通过图、`finalize_receipt.json`、刷新后接触表与正式交付图
- AGY 门禁：开工前 `ask_question` 三选一、`quota-reserve` / `reconcile`、`author ≠ inspector`、`stamp-visual-audit`、Stage A 返修级联 `prototype-sheet --stage wave1|wave2` + `build-char-sheets`、`finalize`，非零即停上报；收口回传 `≤ 5 行` 摘要
- 细则：[`references/fix-5step-surgery-details.md`](./references/fix-5step-surgery-details.md)（供外协方/视觉工兵引用，AGY 不读）
