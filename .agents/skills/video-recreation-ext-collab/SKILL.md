---
name: video-recreation-ext-collab
description: "视频复刻 0agy 外协补充总纲（挂入现有 P1–P4/fix 主链路由，不另立平行路由；含通用 0agy 工具链 + 16:9→9:16 流派 --profile historical_9x16 + 16:9→16:9 流派 --profile historical_16x9 + P2 Autopilot）。触发：「外协复刻」「零AGY复刻」「近零额度复刻」「ext_bridge」「AI Studio写提示词」「GPT审图」「api审图」「Gemini桌面端审图」「历史片复刻」「16:9转9:16」「historical_9x16」「16:9复刻16:9」「historical_16x9」「横屏复刻」「video_eye」「ab_split_qc」「p2_autopilot」「video-recreation-ext-collab」。"
---

# 视频复刻 0agy 外协补充总纲（挂入主链路由 · 双流派）

> **定位**：本 Skill 是现有视频复刻主链 12 条路由（`p1.w1..p4.b` / `vr.fix`）的近零 AGY 额度外协补充（`sop/channels.yaml` `ext` 模式），**不另立平行任务路由，不绕过既有 V4.9 门禁**。
> **防读大**：勿整读 `tools/ext_collab/RUNBOOK_ZERO_AGY.md`（21KB）；直接经 `python tools/skill_index.py route <主链步骤或口令>` 加载当前阶段与对应流派分块卡（按阶段分块）。

## 1. 0agy 双流派与主链挂载映射

| 流派 | 状态 | 主链挂载位（按阶段分块，零重复） |
| :--- | :--- | :--- |
| **流派 A：`16:9 → 9:16`**（`--profile historical_9x16` · 历史老电影/横转竖 1:1 复刻） | **已落地** | `p1.w1..w4` → [`references/profile-16x9-to-9x16-p1.md`](./references/profile-16x9-to-9x16-p1.md)<br>`p2.waves / p2.qc / vr.fix` → [`references/profile-16x9-to-9x16-p2.md`](./references/profile-16x9-to-9x16-p2.md)<br>`p4.a / p4.b` → [`references/profile-16x9-to-9x16-p4.md`](./references/profile-16x9-to-9x16-p4.md) |
| **流派 B：`16:9 → 16:9`**（`--profile historical_16x9` · 横屏同画幅 1:1 复刻） | **已落地** | `p1.w1..w4` / `p2.waves / p2.qc / vr.fix` / `p4.a / p4.b` → [`references/profile-16x9-to-16x9.md`](./references/profile-16x9-to-16x9.md) |

## 2. 0agy 命令速查（`python -X utf8 tools/ext_collab/ext_bridge.py …`）

官方 `gemini_official_video` 专做动态视频（`ADR-0007`：禁 `low` 档）。静态审图主力为 `codex_sol_bridge`（P2 Autopilot 默认）与 GPT `api_vision`（`gpt-6.3-astra` · `tools/openai_api_guard` 私有配置共享并发池与单工作区预算）。`gemini-relay` 已弃用。

### 表 A · 历史复刻双流派专属（`--profile historical_9x16 | historical_16x9`）

主链与子命令均通过 `--profile historical_9x16`（默认，横转竖 9:16）或 `--profile historical_16x9`（横复刻横 16:9 同画幅）选路，默认视频帧率统一锁定 `24fps`（禁 60fps）。

| 命令 | 产物与门禁 |
| :--- | :--- |
| `hist-cut` | 本地 CFR 切点、自适应抽帧、运动预检与流派规格写入（`--profile` / `--target-aspect`） |
| `hist-run` | 官方 `gemini-4-neon` V2（2.5 FPS `high` 整集根缓存 `store=True`，L2/L3 `high`/`medium` 同档，禁 `low`）+ 导出全量静态帧写词包交 AGY 子代理看原帧写词 |
| `hist-ingest-frame-prompts` | 校验并回填 AGY 子代理看 1080p 原帧撰写的静态首尾帧提示词至 `shots_l3.json` 与 `production_sheet.csv`（`--strict` 硬门禁） |
| `hist-qc-frames` | GPT `api_vision` 1–5 整数分制（含 `narrative_meaning_fidelity` / `SEMANTIC_MISMATCH` 一票否决）与 `enforce_qc_gate` |
| `hist-ab-split` | 等高等比（`hstack`）或等宽上下（`vstack`）零变形 AB 对照片 |
| `hist-ab-preview` | 0 成本 24fps 整集 AB 对照预览卷（优先于付费动态质检） |
| `hist-qc-video` | 单镜三级漏斗 L4-0 → L4-1（`gpt-6.3-astra`）→ L4-2（`gemini-4-hydrogen`） |
| `hist-qc-batch` | 批量三级漏斗、断点续跑与 `qc_summary.json` |
| `hist-patch` | 复用 44h `file_uri` 单镜视频词微创补写（遇 `FRAME_DEFECT` 拦回 P2，2 轮止损） |

### 表 B · 常规改名短剧 0agy（含本地看板、交付台与 P2 Autopilot）
<!-- anchor: board_ui -->

> 本地可视化入口：`tools/ext_collab/启动本地看板.bat`（进度看板 `launch_board.py` / `agent_board.py`）与 `tools/ext_collab/启动交付台.bat`（P2 交付台 `p2_desk.py` / `ext_desk.py`）；常规改名短剧保留一代手工打包与本地确定性 W4 合稿（`pack-w2`/`pack-w3`/`validate-p1`/`pack-p1-audit`/`merge-p1-audit`/`build-w4`）；P2 多账号隔离自动入队/生图/审图/交接由 `p2_autopilot.py` + `p2_pack_ingest.py` + `p2_flow_daemon_mgr.py`（默认 `codex_sol_bridge` 审图，自动透传 `remake_profile` 与 `aspect_ratio`）承担。二代 `ext_autopilot` / `chrome-*` 与已弃用的 `gemini-relay` 已归档至 `tools/ext_collab/_archive_legacy/`。

| 命令 | 产物与门禁 |
| :--- | :--- |
| `status` / `doctor-api` / `doctor-openai` / `doctor-secondary` | 断点与活跃通道体检（`runtime_core.py`） |
| `desk` / `p2-enqueue` / `p2-autopilot-status` / `p2-ledger-sync` | 本机交付台与 P2 多账号隔离自动生图/审图队列 |
| `pack-w2` / `pack-w3` / `validate-p1` / `pack-p1-audit` / `merge-p1-audit` / `build-w4` | 一代手工打包：W2/W3 写词、盲审与 W4 本地合稿 |
| `run-p2-qc` / `pack-p2-qc` / `apply-p2-qc` / `extract-fallback` / `audit-chain-seams` | 异源 4x 选优（跨批次自动注入 `[ANCHOR]` 星形锚点条）、双写、补救与同镜链式 `sha256` 接缝确定性审计 |

## 3. 0agy 共用绝对红线
<!-- anchor: redlines -->

1. **零绕过主链门禁**：100% 走 `stamp-visual-audit` / `finalize` / `check-delivery` / `enforce_qc_gate`，非零退出码即停上报。
2. **`0agy` 根主控零看图**：静态审图一律交 `api_vision`（`gpt-6.3-astra`）或独立子代理；仅常规改名短剧可点名用桌面端备选 `tools/ext_collab/gemini_skills/video-recreation-qc/`（每轮附件 `≤ 10`，中文 `reason ≥ 12` 字禁撞词）。
3. **两阶段救急时序锁**：首轮普通 `REMEDY` 未跑完 Flow Round 2 补救前，严禁提前抽取 `fallback_jobs.json` 消耗 AGY 原生生图额度。
4. **只读保护与云端清理**：`pilot_test/`、`tmp/` 基准与 `<GDRIVE_ROOT>\` 源母本严格只读；官方 Files API 临时/分集视频用完必删；回归单测：`python -X utf8 -m unittest discover -s tools/ext_collab/tests -b`。
