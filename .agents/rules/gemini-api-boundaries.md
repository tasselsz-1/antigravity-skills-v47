---
trigger: model_decision
description: >-
  官方 Gemini API 与已弃用 Gemini 中转（gemini-relay）的职能硬边界及防污染规范。gemini-relay 已正式弃用，外协静态审图、P4A L4-1 与非视频任务统一切换至 GPT API（OPENAI_BASE_URL=https://api.openai.com/v1 · gpt-6.3-astra，批量 high / 深度核查 max 走 Responses SSE）；官方 Gemini API 专责原生动态视频（含 L1/L2/L3 拆解与 L4-2 动态分屏精检）。凡涉及调用 Gemini API、检查 GOOGLE_GEMINI_BASE_URL 防污染或历史代码兼容时必须读取本规范。
---

# 官方 Gemini API 职能边界、Gemini 中转弃用声明与防污染规范

> **重大变更（2026-12-05 起，按 `ADR-0007` / `ADR-0010` 同步）**：**`gemini-relay`（`GEMINI_RELAY_API_KEY` + `https://api.openai.com` Gemini v1beta 中转）已正式弃用（DEPRECATED）**。所有原走 `gemini-relay` 的静态审图（外协 P1 盲审、P2 4x 选优、历史片 9:16 首尾帧对比、以及 `standard`/`ext` 两模式统一的 P4A L4-1 抽帧审图）与其他非视频任务，**统一切换至工作区 GPT API 通道（`api_vision` / `openai_api` · 默认 `gpt-6.3-astra`，批量 `high` / 深度核查 `max` 走 `/v1/responses` SSE，受 `openai-api-limits.md` 保护）**；标准模式（`standard`）下 P1-W3/P2/fix 静态审图仍按 `sop/channels.yaml` 走 `gemini_agy`。

## 0. 官方 Gemini API vs GPT API 视觉通道 vs 已弃用 Gemini 中转职能硬边界（必读）

| 通道 | 环境变量 / 端点 | 当前状态与唯一职责 | 硬禁区 |
| :--- | :--- | :--- | :--- |
| **官方 Gemini API (`gemini_api`)** | `GEMINI_API_KEY` → 直连 `https://generativelanguage.googleapis.com`（官方 Interactions + Files API） | **专责原生动态视频理解（纯 Gemini 4 V2 定型 · `ADR-0007`）**（经 `video_eye.py` / `gemini_api_adapter.py` / `gemini_video` MCP）：① L1/L2/L3 与单镜补写 `PATCH` 锁 **`gemini-4-neon`**（思考默认 `high`，允许整条星形链一致使用 `medium`，**硬禁 `low`**；V2 整集 L1 总根与 L2+L3、`PATCH` 均锁 `high` 分辨率吃满 95% 星形隐式缓存）；② **L4-2 左右分屏动态精检**锁 **`gemini-4-hydrogen`**（强制 `resolution="high"` + `thinking_level="medium"`） | **严禁**用于纯静态单图/多图审图（`extra_image_paths` 仅允许 `PATCH` 随原镜视频挂载 9:16 首尾帧）或其他非视频任务；严禁使用已停用的旧代模型或 `low` 思考档位 |
| **GPT API 视觉与非视频通道 (`api_vision` / `openai_api`)** | `OPENAI_API_KEY` + `OPENAI_BASE_URL=https://api.openai.com/v1`（默认 **`gpt-6.3-astra`**，批量 `high` / 深度核查 `max` 走 Responses SSE，经 `tools/openai_api_guard`） | **外协静态审图、P4A L4-1 与非视频主力**（口径见 `sop/channels.yaml`）：外协 P1 独立盲审、P2 4x 选优、历史片首尾帧多图比对（16:9 原帧 + 肖像 + 9:16 首尾帧）、`standard`/`ext` 两模式 P4A L4-1 抽帧审图（支持 `segment_then_scene` 同会话连贯审图） | 遵守 `openai-api-limits.md` 私有配置共享并发池（单工作区可配置并发预算）并发锁；不传整段原生视频文件 |
| **Gemini 中转 API (`gemini_relay`)** | 永久弃用 | 运行时硬拒（仅存离线迁移兼容） | 严禁读取 `GEMINI_RELAY_API_KEY`、调用 `gemini_relay_guard`、启动 `--qc-backend gemini_relay` 或回退到官方 Key |

## 1. 官方 Key 防污染红线（仍然强制生效）

- **官方 Key 零污染红线（最高优先级）**：
  - 原有官方 `GEMINI_API_KEY` 与 `GOOGLE_API_KEY` **保留不动**，专供官方直连动态视频引擎使用。
  - **严禁写入全局 `GOOGLE_GEMINI_BASE_URL`，也禁止在工作区 `.env` 配置 Gemini 中转地址**——本机 `google-genai 3.6.1` 会自动读取全局 `GOOGLE_GEMINI_BASE_URL`，若全局设置会导致官方 `GEMINI_API_KEY` 被误发往中转站引发 `401` 或密钥外泄。
  - 官方直连客户端必须在代码内显式锁定 `base_url="https://generativelanguage.googleapis.com"`。
- **密钥零泄漏**：任何 API Key 仅存 Windows 用户级环境变量，严禁落盘到代码、日志或 `.env`。

## 2. 纯 Gemini 4 参数梯队、缓存计费与全局预算熔断（`ADR-0007` V2 定型）

| 阶段 | 锁定模型 | 分辨率 | FPS | 音频层 | 档位 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **L1 整集总根建档** | `gemini-4-neon` | **`high`（280 tok/帧）** | **`2.5`** | `["frames", "audio"]` | `flex` | 默认 `high` 思考（允许同星形链一致 `medium`，硬禁 `low`）；`store=True` 产全集圣经 + 全局画风/负向/角色底座，供 L2+L3 星形复用 |
| **L2+L3 单场出词** | `gemini-4-neon` | **`high`（280 tok/帧）** | `2.5` + 高动尾部 `5.5–6.0` | `["frames", "audio"]` | `flex` | 与 L1 同星形链一致思考档位（默认 `high` / 允许同链 `medium`，禁中途切换或 `low`）；星形挂 `previous_interaction_id` 吃满 95% 隐式缓存 |
| **PATCH 单镜补写** | `gemini-4-neon` | **`high`** | `4.0–6.0`（默认 `4.5`） | 按原镜对白保留 | `standard` | 唯一允许 `extra_image_paths` 附定稿 9:16 首尾帧；仅微创改视频词 |
| **L4-2 分屏精检** | `gemini-4-hydrogen` | **`high`** | `3.0` / 高动 `4.5` | 默认 `["frames"]` | `flex` | 仅查口型同步时显式 `--keep-audio-for-lipsync`；`finally` 必删临时片 |

- **定价与隐式缓存铁律**：Gemini 4 全 1M 窗口统一平价（无 >200K 跳档；Flex 5 折）。隐式缓存命中下限为前缀 ≥ `4,096` tokens 且多轮增量 ≥ `2,050` tokens，因此 L2+L3 锁 `high`（280 tok/帧）既稳吃 95% 星形缓存又显著压低高价 Output 返修率。
- **Flex 禁静默降级**：离线批量默认 `service_tier="flex"`（超时 ≥ 660s，瞬态重试 2 次）；耗尽后直接停机报错，**严禁静默切 `standard` 原价**（仅显式 `--allow-standard-fallback` 放行）。
- **44h 复用与全局预算熔断**：整集 `file_uri` 单次上传后保留至 `p4.b` 封板再 `delete_episode`（供后期 `hist-patch` 直接复用，不设 `--delete-after` 默认清除）。全部 3 个官方入口（`video_eye.py` / `gemini_api_adapter.py` / `gemini_video_analyze.py`）统一写入 `~/.gemini/official_gemini_usage.jsonl` 并做调用前熔断（默认日上限 `$10` 北京时间、单集上限 `$4`，仅 `OFFICIAL_GEMINI_BUDGET_OVERRIDE=1` 放行；查询 `ext_bridge.py video-eye budget`）。
