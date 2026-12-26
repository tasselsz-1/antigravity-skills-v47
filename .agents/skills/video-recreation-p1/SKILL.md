---
name: video-recreation-p1
description: "视频复刻第一棒：切分ASR、导演圣经锁模、微场次双轨出词盲审与合稿三表终检。触发：「第一棒」「P1」「视频切分」「出脚本和视频提示词」「P1-窗1」「P1-窗2」「P1-窗3」「P1-窗4」。"
---

# 视频复刻 · 第一棒专属总控（P1 · V4.7）

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **🛑 遇错即停铁律**：Colab 异常、`TransNetV2` 失败、常规云端流程 `colab_cpu_verified != true`、双盲审打回 1 次仍未过，或 `verify-cuts` / `stamp-visual-audit` / `verify-script-alignment` 返回非零退出码时，**一律原地停机保留现场上报，严禁 `--force-local`、篡改校验、伪造审图或跳步**。

## 一、起手状态检查与顶层硬红线
<!-- anchor: redlines -->

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第NN集>"
```

- **AGY 定位**：仅做按窗派单、磁盘门禁核验与遇错即停上报，**严禁跨窗通读细则**；各环节通道严格按 `sop/channels.yaml` 执行。
- **硬红线**：`author ≠ inspector`（显式异源 `run_id`）；官方 Gemini API（`gemini_official_video`）**仅限原生动态视频拆解，严禁静态审图**；GPT API（`tools/openai_api_guard`）私有配置共享并发池与单工作区预算，`gemini-relay` 已弃用；全链路禁水印；根主控严禁看图、严禁越级。
- **AGY 内部旧调度与专业辅卡细则（供外协/标准微主管按需引用，AGY 路由层不读）**：[`references/p1-dispatch-legacy-notes.md`](./references/p1-dispatch-legacy-notes.md)

## 二、按窗派单卡（`W1` → `W4`）

### p1.w1 切分与ASR窗（`W1_COLAB_TRANSNET_SPLIT` / `P1_A_CUT_AND_BIBLE`）
<!-- anchor: window_dispatch -->
- 输入：完整原视频、跨集薄卡 `全局设定/全剧世界观与角色注册表.json`
- 执行方：`gemini_agy`（standard）/ `program`（ext）；禁 `codex`
- 派单命令：`python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/cloud_pipeline.py ...`（Colab `--gpu T4` TransNetV2+ASR 零 SSH 优先）→ `batch_ops.py clean-source-frames` / `build-storyboards`
- 回收产物：`正片母本_CFR.mp4`、`中间文件/原片分析/{ep}/物理切点清单.json`、`phase1_colab_done.json`、`storyboard_grids/storyboard_index.json`、`ref_clean_frames/*_净参考.jpg`、`中间文件/在制工作区/{ep}/asr_transcript.json`
- AGY 门禁：`historical_9x16` 验本地 `hist-cut` 产物与 CFR 切点，免 Colab 校验。常规云端流程验 `colab_cpu_verified == true`、Colab 强清 `/tmp/rclone.conf` 并 `colab stop`（`Active assignments: 0`）、`batch_ops.py phase-status` 非零即停上报
- 细则：[`references/w1-cut-asr-storyboard.md`](./references/w1-cut-asr-storyboard.md)；0agy 16:9→9:16 补 `ext_bridge.py hist-cut`（`profile-16x9-to-9x16-p1.md`，16:9→16:9 留空）

### p1.w2 导演圣经、锁模与Stage A窗（`W2_OPUS_BIBLE_AND_MODEL_LOCK`）
- 输入：`物理切点清单.json`、`asr_transcript.json`、`storyboard_grids/`、跨集薄卡
- 执行方：`gemini_agy`（standard）/ `ext_aistudio`（ext）；备选 `gemini_official_video`（仅视频拆分）；禁 `api` / `codex` / `gemini_relay_vision`
- 派单命令：`python <WORKSPACE_ROOT>/tools/ext_collab/ext_bridge.py pack-w2 --episode-dir "<EP>"` 或 `ext_bridge.py autopilot --project-dir "<PROJ>" --episode "<EP>" --writer-backend aistudio_assist|gemini_api`；本地锁模切片跑 `batch_ops.py build-cuts` / `slice-segments`
- 回收产物：`episode_director_bible.json`、`style_and_cast.json`、`cuts.csv`、`分集/{ep}/原视频段落/segment_XX.mp4`、`stage_a_visual_audit.json`
- AGY 门禁：`batch_ops.py verify-cuts`（独立可信终点 `≥ 99.5%`）、`batch_ops.py stamp-visual-audit`（Stage A 异源盖戳 `author ≠ inspector`），非零即停上报
- 细则：[`references/w2-bible-routing-stage-a.md`](./references/w2-bible-routing-stage-a.md) · [`references/flow-routing-rules.md`](./references/flow-routing-rules.md)；0agy 16:9→9:16 补 `ext_bridge.py hist-run` 纯 Gemini 4 星形底座（`profile-16x9-to-9x16-p1.md`）

### p1.w3 微场次双轨出词与独立异源盲审窗（`W3_MICRO_SCENE_PROMPTS_AND_AUDIT` / `P1_B_SCENE_DIRECT_WRITE`）
- 输入：`episode_director_bible.json`、`style_and_cast.json`、`cuts.csv`、`ref_clean_frames/`
- 执行方：写词 `gemini_agy`（standard）/ `ext_aistudio`（ext，备选 `gemini_official_video`，禁 `api`/`codex`）；盲审 `gemini_agy`（standard）/ `api_vision`（ext 主力 `gpt-6.3-astra`，备选 `ext_gemini_desktop`，**禁 `gemini_official_video` 与已弃用 `gemini_relay_vision`**）
- 派单命令：`ext_bridge.py pack-w3` / `validate-p1` / `pack-p1-audit` / `merge-p1-audit` 或 `ext_bridge.py autopilot --writer-backend aistudio_assist|gemini_api --qc-backend openai_api --audit-granularity segment_then_scene`（经 `tools/openai_api_guard` 总并发 20）
- 回收产物：微场次 5 槽位英文生图词（`Image 1 = 净源帧`）+ 双轨视频提示词草稿、`prompt_visual_audit.json`
- AGY 门禁：`ext_bridge.py validate-p1`、`batch_ops.py stamp-visual-audit`（全单元异源 `run_id`、`author ≠ inspector`、禁水印），打回 1 次仍未过或非零即停上报
- 细则：[`references/w3-scene-prompts-audit.md`](./references/w3-scene-prompts-audit.md) · [`references/flow-routing-rules.md`](./references/flow-routing-rules.md)；0agy 16:9→9:16 补星形 L3 出词/零裁切与 Veo/Omni 词契约（`profile-16x9-to-9x16-p1.md`）

### p1.w4 合稿、三表与对齐终检窗（`W4_MERGE_TABLES_AND_ALIGNMENT`）
- 输入：过审微场次产物、`prompt_visual_audit.json`、`cuts.csv`、`asr_transcript.json`
- 执行方：`api`（standard，经 `tools/openai_api_guard`）/ `program`（ext）；点名切 `codex`（`codex_sol_run`，留存同集 `thread_id`）
- 派单命令：`python <WORKSPACE_ROOT>/tools/ext_collab/ext_bridge.py build-w4 --episode-dir "<EP>"`（先跑本地零额度确定性合稿）；余下修稿/判断经 `python -m tools.openai_api_guard exec -- ...` 或点名 `codex_sol_run(brief_file=...)`
- 回收产物：`Wave 1..4` `待生图帧清单.json`、《导演脚本.md》、《视频提示词.md》（同步 `当前主稿.md` SHA-256）、`分镜头脚本.xlsx`、`台词生成表.xlsx/.csv`、`字幕时间轴.csv/.srt`
- AGY 门禁：`historical_9x16` 验收 `episode_bible.json`、各场 `scene_XX_lighting.json`、`shots_l3.json` 与 `production_sheet.csv` 的切点和镜号对齐。常规流程执行 `batch_ops.py verify-cuts`、`batch_ops.py verify-script-alignment --require-visual-audit`、`batch_ops.py phase-status`（全 PASS 后回传 `≤ 15 行` 交接 `video-recreation-p2`，非零即停上报）
- 细则：[`references/w4-merge-tables-gate.md`](./references/w4-merge-tables-gate.md)（供外协方 prompt 引用，AGY 不读）

<!-- SOP:BEGIN stage_p1 -->
### P1 阶段 SOP 登记速查（V4.9 · 自动同步自 `sop/*.yaml`）

| 字段 | 自动登记值 |
| :--- | :--- |
| **SOP 版本** | `V4.9` |
| **合法状态枚举** | `P1_A_CUT_AND_BIBLE` / `P1_B_SCENE_DIRECT_WRITE` / `W1_COLAB_TRANSNET_SPLIT` / `W2_OPUS_BIBLE_AND_MODEL_LOCK` / `W3_MICRO_SCENE_PROMPTS_AND_AUDIT` / `W4_MERGE_TABLES_AND_ALIGNMENT` |
| **触发词** | `第一棒` / `P1` / `视频切分` / `出脚本和视频提示词` / `P1-窗1` / `P1-窗2` / `P1-窗3` / `P1-窗4` |
| **核心常量** | `cuts_min_coverage=0.995` · `cuts_max_gap_s=0.5` |
| **绑定模型角色** | （不直接调用生成模型或见关联执行器） |
| **关联调用 Skill** | [`video-prompt-writer/SKILL.md`](../video-prompt-writer/SKILL.md)、[`character-scene-style/SKILL.md`](../character-scene-style/SKILL.md) |
| **上游输入（consumes）** | （原片与项目初始化输入） |
| **核心产出（produces）** | `中间文件/原片分析/{ep}/cuts.csv`、`中间文件/原片分析/{ep}/物理切点清单.json`、`中间文件/原片分析/{ep}/phase1_colab_done.json`、`中间文件/原片分析/{ep}/storyboard_grids/storyboard_index.json`、`中间文件/原片分析/{ep}/ref_clean_frames`、`中间文件/在制工作区/{ep}/asr_transcript.json`、`中间文件/在制工作区/{ep}/episode_context_bible.json`、`中间文件/在制工作区/{ep}/episode_director_bible.json`、`中间文件/在制工作区/{ep}/style_and_cast.json`、`中间文件/在制工作区/{ep}/待生图帧清单.json`、`中间文件/在制工作区/{ep}/prompt_visual_audit.json`、`分集/{ep}/{ep}_视频提示词.md`、`分集/{ep}/{ep}_分镜头脚本.xlsx` |
<!-- SOP:END -->
