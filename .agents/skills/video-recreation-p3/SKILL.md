---
name: video-recreation-p3
description: "视频复刻第三棒：Colab 48kHz心声旁白、投喂手册与配乐词、九项终检及LibTV衔接。触发：「第三棒」「P3」「克隆台词」「生成投喂手册」「九项终检」「第三棒LibTV」。"
---

# 视频复刻 · 第三棒专属流程（P3 · V4.7）

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **🛑 遇错即停铁律**：Colab 语音合成失败、`声线母本批准清单.json` 三元组失配、`pack-delivery` 命中分档越界或 `2026-12-05` 退役模型阻断，或 `check-delivery` 正式集九项终检返回非零退出码时，**一律原地停机保留现场上报，严禁绕过、篡改或跳步**。
>
> **硬红线与 AGY 边界**：配音与声线母本按 **ADR-0011** 视音解耦至独立执行器 `voice-dubbing-studio`（默认 Colab 云端并强释卡、严禁静默降级本地 GPU，仅显式 `--compute local-gpu --approve-local-gpu` 放行白名单 `VoxCPM 2`；露脸开口镜 100% 原生直出，旧版单句心声/旁白兼容保留）；GPT API（`gpt-6.3-astra` · `openai_api_guard`）私有配置共享并发池（单工作区可配置并发预算，gemini-relay 已弃用）；`libtv` MCP 由 AGY 经 `agy_exclusive` 单步中继并交回原执行通道（默认 `api` / 点名 `codex` 经 `codex_sol_reply`）；双轨解锁允许先跑 `pack-delivery --flow-only` 启动 `P4-0` 720p，完成后须补跑完整 `pack-delivery` + `check-delivery`（默认 `--voice-mode decoupled`，旧版声线硬检传 `--voice-mode legacy`）。

## 派单卡

### p3.delivery 第三棒音频合成、投喂手册、静态九项终检与可选 LibTV 衔接（`P3_DELIVERY_VERIFY`）
<!-- anchor: dispatch_card -->
- 输入：`cuts.csv`、`当前制作审核分类.json`、`声线母本批准清单.json`、`分集/{ep}/{ep}_台词生成表.csv`
- 执行方：`api`（standard，经 `tools/openai_api_guard`）/ `api`（ext）；点名切 `codex`（`codex_sol_reply` 复用同集 `thread_id`）；程序先跑 `batch_ops.py`；`libtv` MCP 由 `agy_exclusive` 单步中继
- 派单命令：
  1. 状态与前置解锁：`batch_ops.py phase-status --ep-dir "<EP>"`；`batch_ops.py pack-delivery --project-root "<项目根目录>" --episode "第NN集" --flow-only`（解锁 `P4-0`）
  2. Colab 48kHz 心声/旁白与配乐：`batch_ops.py build-voice-colab --project-root "<项目根目录>" --episode "第NN集" --stage dialogue`（趁 Flow 冷却窗并行）
  3. 完整投喂手册与账单：`batch_ops.py pack-delivery --project-root "<项目根目录>" --episode "第NN集"`
  4. 可选 LibTV（即梦之后，须用户确认算力再 `--run`）：`python <WORKSPACE_ROOT>/.agents/skills/libtv-video-runner/scripts/libtv_runner.py doctor|inspect-episode|batch --channel seedance [--stage-only] --json`
- 回收产物：`分集/{ep}/台词音频/*.wav`（`48000Hz Mono pcm_s16le`）、`分集/{ep}/{ep}_多模态视频推流投喂手册.md`、`第三棒_视频推流投喂总表.json`、`中间文件/索引与制作记录/交付自查状态/{ep}_第三棒静态九项核验.json`
- AGY 门禁：`batch_ops.py check-delivery --project-root "<项目根目录>" --episode "第NN集"`（默认 `--voice-mode decoupled` 按 ADR-0011 视音解耦由 `voice-dubbing-studio` 接管；旧版声线目录硬检传 `--voice-mode legacy`）、Colab `colab stop`（`Active assignments: 0`）；全 PASS 后回传 `≤ 15 行` 交接 `video-recreation-p4`，非零即停上报
- 细则：[`references/p3-execution-details.md`](./references/p3-execution-details.md)（供外协方/GPT 通道 prompt 引用，AGY 不读；视音解耦后配音统一由独立执行器 `voice-dubbing-studio` 承担，外部执行器 `voice-dubbing-studio` / `colab-ssh-rclone` / `libtv-video-runner` 按需 `toc`）

<!-- SOP:BEGIN stage_p3 -->
### P3 阶段 SOP 登记速查（V4.9 · 自动同步自 `sop/*.yaml`）

| 字段 | 自动登记值 |
| :--- | :--- |
| **SOP 版本** | `V4.9` |
| **合法状态枚举** | `P3_DELIVERY_VERIFY` / `WAIT_HUMAN_VIDEO_DROP` |
| **触发词** | `第三棒` / `P3` / `克隆台词` / `生成投喂手册` / `九项终检` / `第三棒LibTV` |
| **核心常量** | `flow_sunset_date=2026-12-05` · `cuts_min_coverage=0.995` · `cuts_max_gap_s=0.5` |
| **绑定模型角色** | （不直接调用生成模型或见关联执行器） |
| **关联调用 Skill** | [`libtv-video-runner/SKILL.md`](../libtv-video-runner/SKILL.md)、[`voice-dubbing-studio/SKILL.md`](../voice-dubbing-studio/SKILL.md) |
| **上游输入（consumes）** | `中间文件/原片分析/{ep}/cuts.csv`、`中间文件/在制工作区/{ep}/当前制作审核分类.json` |
| **核心产出（produces）** | `中间文件/索引与制作记录/交付自查状态/{ep}_第三棒静态九项核验.json` |
<!-- SOP:END -->

<!-- SOP:BEGIN model_capabilities_flow -->
### Flow / 视频模型能力与退役日速查（自动同步自 `sop/models.yaml`）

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
<!-- SOP:END -->
