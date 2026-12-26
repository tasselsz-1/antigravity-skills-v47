# 第二棒平台边界、生图三通道展开与子卡路由细则（迁自 video-recreation-p2/SKILL.md）

> 本文件逐字保留原 ideo-recreation-p2/SKILL.md 的定岗边界、平台硬边界、三路生图展开与子卡说明，供外协方或标准模式工兵按需引用；AGY 路由层只读派单卡 SKILL.md。

- **定岗与职责边界**：
  - **第二棒微主管（非审图调度与执行）**：**程序先跑 `batch_ops` → GPT 双通道（默认 `api`（primary） · `https://api.openai.com/v1` · `gpt-6.3-astra` 经 `tools/openai_api_guard` 私有配置共享并发池与单工作区预算；gemini-relay 已正式弃用，严禁新路由；点名切 `codex` · `gpt-6.2-sol` via `codex_sol_bridge` 并复用同集 `P1-W4` 的 `thread_id`；见 `sop/channels.yaml`）**，负责声线母本调度、`plan-batches` 分波物化、批次编排与 `finalize`/`organize` 归位收口（纯写盘用 `workspace-write`，本机/联网 CLI 用 `danger-full-access`；**严禁看图**）；
  - **AGY 独占工具与审图代跑桥接**：涉及 AGY 独占工具（`codex_image_bridge` MCP，或 `local` 通道经 `invoke_subagent`/`run_workflow` 拉起 `image-generator`，仍严禁进 `swarm` worker）以及视觉审图时，由 Root/AGY 轻量路由（`gemini-4-hydrogen-medium` / `flash`）机械代跑该单步并落盘结果，再交回 GPT 同一通道推进收口（`codex` 通道经 `codex_sol_reply` 同线程续跑；持图双检标准模式 `gemini-4-neon-high`、外协主力 GPT `api_vision`，Gemini 桌面端仅点名备选）；
  - **机械生图包工头**：`model="flash"` 轻量生图通道（单工兵 `≤ 25 步`），100% 照第一棒过审盖戳的 `jobs.json` 英文词与 `image_refs` 机械执行，严禁改词或翻转 `Image 1`；
  - **持图双检员（保留 Gemini 原生多模态）**：池 A `gemini-4-neon-high`（高难度画风一致性疑难批次可派池 B `claude-sonnet-5-5-high` 跨池复核，单工兵 `≤ 25 步`），与 `codex`/`google_flow` 保持严格异源双检。
- **🛑 平台调度实测硬边界（必守）**：`swarm` worker 工具集不含 `invoke_subagent` / `generate_image`，因此**第二棒需要调 `image-generator` 的 AGY 代跑路由与批次生图包工头必须通过 `invoke_subagent` 或 `run_workflow` 拉起**（严禁把生图包工头放进 `swarm` worker）；纯文本/脚本/独立持图双检员可走单席位 `swarm`。
- **🎛️ 生图后端三选一硬闸门（开工前必确认，严禁私自默认）**：
  - 进入任何生图波次（`Wave 1..4`）前，若用户本轮未明确指定后端且派单未显式携带 `IMAGE_BACKEND=codex|local|flow`，**主会话必须先通过 `ask_question` 询问用户三选一**（后台微主管遇缺省立即停机回传主会话询问，不得自行替用户决定）：
    1. **`codex`（本机桌面端 Codex 独立子代理 · `codex_image_bridge` MCP，推荐省 Gemini 额度）**：走本机桌面端 `codex.exe` 原生 `ImageGen`（0 Gemini 生图额度），严格 **1 镜 1 独立隔离 `codex exec` 进程**（零共享上下文、`agents.max_depth=0`、禁看图自检、禁改词、仅调 1 次 `ImageGen`，默认并发 `4`、连续 `2` 败止损），由桥接自动执行 V4.7 `batch_ops.py save-unit`（严禁混用旧版 `~/.codex/tools/batch_ops.py`）并落盘 `codex_bridge_ledger.json`（提供 `author_run_id = codex:<thread_id>` 天然满足跨厂商异源双检）。
    2. **`local`（本地 Antigravity 内置生图 · `image-generator`）**：走 `quota-reserve` / `quota-reconcile`（`≤ 60` 次硬上限 + 跨窗 429 冷却锁）+ `image-generator` 单次调用硬锁 + `≤ 2` 路并发 + `save-unit`。
    3. **`flow`（Google Flow 0 积分 4x 纯 1K 自动生图 · `flow-image-runner`）**：走 `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_image_runner.py --adapter video-recreation-p2`（Ultra 5x **0 积分**、默认 `4x` 选优纯 1K 原生交付 + 2×2 选优接触表、单波热会话 Chrome + Start-to-Start 节拍、一轮单 Project、双池 `auto` 路由 [`hero` 保 `nano-pro`、`normal` 满池切 `nano2`]、全局单飞锁 + 合并 10m `≤ 8`（WAF 恢复期 `≤ 6`）token + 零自动重试），选优写回后自动触发 `batch_ops.py save-unit`，并以 `author_agent="google_flow"` 进入异源跨池持图双检。
  - 用户本轮已明确说出“用 Codex”、“用本地/Gemini”或“用 Flow”时直接锁死执行，不重复反问；同一批次内严禁混用通道。
- **工兵派单必读契约（防少读规则）**：派单首行必须显式传入本岗必读精确路径与已确认的 `IMAGE_BACKEND=codex|local|flow` 并要求开工首步先 `read_file`——环节 1–3 传 `stage-voice-and-stage-a.md`（执行 `Wave 1/2` 生图双检时同步复用 `stage-batch-gen-and-qc.md` 环节 4–5）；环节 4–5 生图包工头传 `stage-batch-gen-and-qc.md`（`IMAGE_BACKEND=flow` 时同时附读 [`flow-image-runner`](../../flow-image-runner/SKILL.md)）；持图双检员加传 [`image-generation-quality.md`](../../../rules/image-generation-quality.md)（分类补救铁律）。

## 二、按环节精准加载子卡（严禁一次全读）

| 当前进度 / 岗位 | 唯一必读子卡 | 核心门禁与交付 |
| :--- | :--- | :--- |
| **环节 1–3**：声线母本、`plan-batches`、`Wave 1`（肖像+场景）→ `Wave 2`（主体） | [`references/stage-voice-and-stage-a.md`](./stage-voice-and-stage-a.md) | Colab `--gpu L4` `VoxCPM 2` 原生 `48000Hz` 捏双母本（仅用于心声 OS/旁白及原生开口镜后期 VC 换音色，不再服务对口型模型）→ `voice-audit` 签发 `声线母本批准清单.json`；`plan-batches` 弹性并窗 `≤ 54` 单元；`prototype-sheet --stage wave1`（2列）与 `--stage wave2`（3列）两阶解锁 |
| **环节 4–5**：`Wave 3`（首帧）→ `Wave 4`（按需尾帧）机械生图、持图双检、`finalize` 与 `organize` | [`references/stage-batch-gen-and-qc.md`](./stage-batch-gen-and-qc.md) | `quota-reserve` 原子预占 + `quota-reconcile` 幂等核销（`≤ 60` 次 + 全局 429 冷却）；`image-generator` 单次调用硬锁 + `≤ 2` 路并发；固定 `Image 1 = 净源帧`；显式异源 `run_id` 双检 → `finalize` → `organize` |

> **按需辅卡（仅工兵核对人设/白底规范时读，微主管不读）**：[`character-scene-style/SKILL.md`](../../character-scene-style/SKILL.md)

## 三、第二棒收口交接

全部 `Wave 1..4` 批次经 `finalize` 与 `organize` 归位无缺口，且 `声线母本批准清单.json` 已签发后，复跑 `phase-status` 确认推进至 `P3_DELIVERY_VERIFY`（简写 P3），向根主控回传 `≤ 15 行` 落盘统计并销毁退出；下一阶段触发 `video-recreation-p3`。
