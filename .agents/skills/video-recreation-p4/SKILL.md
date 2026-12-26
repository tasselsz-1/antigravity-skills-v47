---
name: video-recreation-p4
description: "视频复刻第四棒：P4-0生视频入库、P4A超分换音色与FCPXML、P4B两步封板。触发：「第四棒」「P4」「P4-0」「第四棒生视频」「Veo/Omni生视频」「Flow生视频」「第四棒A/P4A」「第四棒B/P4B」「超分换音色」「生成FCPXML」「成片终检」「封板」。"
---

# 视频复刻 · 第四棒专属总控（P4-0 / P4A / P4B · V4.7）

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **🛑 遇错即停铁律**：Flow 生视频命中限流/熔断/校验非零退出、Colab 运行报错、`build-fcpxml` 缺超分段/缺帧/FCPXML 1.9 DTD 校验失败，或 `phase4-verify-master` / `phase4-confirm-master` 返回非零退出码时，**一律原地停机保留现场上报，严禁绕过限流、自动重试生视频、回退引用 `原视频段落`、伪造人工确认或跳步**。
>
> **硬红线与 AGY 边界**：默认交付 `1K @ 24fps`（`16:9`/`9:16` 按项目锁死，仅用户明确指定才启用 `4K` 或 `--target-fps 60`）；声音 VC 换音色**禁用本地 GPU**（只走 Colab 云端）；GPT API 私有配置共享并发池与单工作区预算；gemini-relay 已弃用；`gflow` MCP 由 AGY 经 `agy_exclusive` 单步中继并交回原执行通道（默认 `api` / 点名 `codex` 经 `codex_sol_reply`）；人工剪辑师 720p 代理审片、达芬奇调色导出与 P4B 人工回看签字红线不变。

## 一、起手状态检查与按需附读
<!-- anchor: redlines -->

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第NN集>"
```

- **四档生产矩阵与旧路由详表（供外协/GPT 通道按需引用，AGY 不读）**：[`references/p4-profiles-and-routing-details.md`](./references/p4-profiles-and-routing-details.md)
- **按需备选 60fps（默认 `24fps` 严禁读取，仅用户明确 `--target-fps 60` 引用）**：[`references/optional-60fps-hfr-sop.md`](./references/optional-60fps-hfr-sop.md)

## 二、按环节派单卡（`P4-0` → `P4A` → `P4B`）

### p4.0 Flow 生视频入库（`WAIT_HUMAN_VIDEO_DROP`）
<!-- anchor: stage_dispatch -->
- 输入：`cuts.csv`、`第三棒_视频推流投喂总表.json`、`分集/{ep}/首尾及关键帧/`
- 执行方：`api`（standard）/ `api`（ext）；点名切 `codex`（`codex_sol_reply`）；`gflow` MCP 由 `agy_exclusive` 单步中继；程序先跑 `flow_runner.py`
- 派单命令：`python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_runner.py sync-index|plan|run|upscale|status --project-root "<项目根目录>" --episode "第NN集"`（先 720p 过 `build-proxy-fcpxml` 定稿再 0 积分换原生 1080p）
- 回收产物：`中间文件/在制工作区/{ep}/原始生成视频/segment_*.mp4`
- AGY 门禁：单飞锁 + **零自动重试** + 非零退出码即停上报、`batch_ops.py build-proxy-fcpxml` 720p 代理定稿
- 细则：外部执行器 `flow-video-runner`（`python tools/skill_index.py toc flow-video-runner`，供外协/执行方引用，AGY 不必通读）

### p4.a 720p 代理定稿、Colab 缺口超分/纯音频 VC 与达芬奇 FCPXML（`P4A_COLAB_VSR_AND_FCPXML`）
- 输入：`原始生成视频/segment_*.mp4`、`cuts.csv`、`第三棒静态九项核验.json`
- 执行方：`api`（`tools/openai_api_guard`），点名切 `codex`。`historical_9x16` 顺序走 L4-0 本地硬检 → L4-1 `api_vision` → L4-2 官方 Gemini 动态视频。超分/VC 仅走 Colab 云端。
- 派单命令：`batch_ops.py build-proxy-fcpxml`（人工断点 ① 定稿）→ `cloud_pipeline.py build-colab`（原生 1K 直通 + `<1080p` 缺口超分 + 按需纯音频 VC，停用对口型模型）→ 达芬奇 Relink 或 `batch_ops.py build-fcpxml`（进人工断点 ② 调色导出）
- 回收产物：`中间文件/在制工作区/{ep}/已超分1K_24fps/segment_*.mp4`、`分集/{ep}/{ep}_达芬奇自动时间线.fcpxml`
- AGY 门禁：`historical_9x16` 的 `qc_summary.json` 必须全 PASS，才准超分及 FCPXML。FCPXML 1.9 DTD 校验、禁回退引用 `原视频段落`、Colab 强清 `/tmp/rclone.conf` 并 `colab stop`（`Active assignments: 0`），非零即停上报
- 细则：[`references/p4a-colab-vsr-fcpxml.md`](./references/p4a-colab-vsr-fcpxml.md) · [`references/p4-profiles-and-routing-details.md`](./references/p4-profiles-and-routing-details.md)；0agy 16:9→9:16 补 `hist-ab-split` / `hist-qc-video` / `hist-qc-batch` L4 三级质检（`profile-16x9-to-9x16-p4.md`，16:9→16:9 留空）

### p4.b 成片技术规格自动门禁与人工回看两步封板（`P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE`）
- 输入：达芬奇渲染母带 `分集/{ep}/{ep}_1K24fps_成片.mp4`（或显式 `4K` 成片）、`分集/{ep}/{ep}_达芬奇自动时间线.fcpxml`
- 执行方：`api`（standard）/ `api`（ext）；点名切 `codex`；**剪辑师人工回看签字不可省略**
- 派单命令：`batch_ops.py phase4-verify-master --project-root "<项目根目录>" --episode "第NN集"` → 人工回看确认对白/口型/字幕 → `batch_ops.py phase4-confirm-master --project-root "<项目根目录>" --episode "第NN集" --reviewer "<姓名>" --confirm-dialogue --confirm-lipsync --confirm-subtitles --notes "<记录>"`
- 回收产物：`中间文件/索引与制作记录/交付自查状态/{ep}_第四棒成片母带终检.json`、`MASTER_SEALED_OK` → `ALL_DONE`
- AGY 门禁：`phase4-verify-master`（含字幕极致零标点硬门禁，通过仅置 `MASTER_TECH_SPEC_PASSED` 停在 `WAIT_HUMAN_MASTER_REVIEW`）→ `phase4-confirm-master`（强绑定 `confirmed_master_sha256`）→ `phase-status` 核验 `ALL_DONE` 后回传 `≤ 15 行` 封板报告，非零即停上报
- 细则：[`references/p4b-master-verify-seal.md`](./references/p4b-master-verify-seal.md)（供外协方 prompt 引用，AGY 不读）

<!-- SOP:BEGIN stage_p4 -->
### P4 阶段 SOP 登记速查（V4.9 · 自动同步自 `sop/*.yaml`）

| 字段 | 自动登记值 |
| :--- | :--- |
| **SOP 版本** | `V4.9` |
| **合法状态枚举** | `P4A_COLAB_VSR_AND_FCPXML` / `P4B_MASTER_VERIFY` / `WAIT_HUMAN_MASTER_REVIEW` / `ALL_DONE` |
| **触发词** | `第四棒` / `P4` / `P4-0` / `第四棒生视频` / `Veo/Omni生视频` / `Flow生视频` / `第四棒A/P4A` / `第四棒B/P4B` / `超分换音色` / `生成FCPXML` / `成片终检` / `封板` |
| **核心常量** | `delivery_resolution=1K` · `delivery_fps=24` · `flow_sunset_date=2026-12-05` |
| **绑定模型角色** | `video.main` → `omni-1.2-flash`（Omni Flash 1.2）；`video.native_speech` → `omni-1.2-flash`（Omni Flash 1.2）；`video.ambient` → `veo-lite`（Veo 3.1 Lite） |
| **关联调用 Skill** | [`flow-video-runner/SKILL.md`](../flow-video-runner/SKILL.md) |
| **上游输入（consumes）** | `中间文件/原片分析/{ep}/cuts.csv`、`中间文件/索引与制作记录/交付自查状态/{ep}_第三棒静态九项核验.json`、`中间文件/在制工作区/{ep}/原始生成视频/segment_*.mp4` |
| **核心产出（produces）** | `中间文件/在制工作区/{ep}/已超分1K_24fps/segment_*.mp4`、`分集/{ep}/{ep}_达芬奇自动时间线.fcpxml`、`中间文件/索引与制作记录/交付自查状态/{ep}_第四棒成片母带终检.json`、`分集/{ep}/{ep}_1K24fps_成片.mp4` |
<!-- SOP:END -->
