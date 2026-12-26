---
trigger: model_decision
description: >-
  OpenAI 兼容主力 API（默认模型 gpt-6.3-astra，批量 high / 深度核查 max 走 Responses SSE）共享并发保护与 429 自动退避通用规范（明确豁免 Codex MCP）。
  凡涉及调用 OPENAI_API_KEY、OPENAI_BASE_URL、OpenAI SDK、OpenAI 兼容 HTTP 接口或编写访问 OpenAI API 的脚本/服务/测试时，必须读取并严格执行本规范。
---

# OpenAI 兼容主力 API 共享并发保护规范（通用公开版）

## 1. 适用边界与豁免项

- **受限范围**：所有直接调用 OpenAI 兼容 API（使用 `OPENAI_API_KEY` / `OPENAI_BASE_URL`）的自动化请求，须遵守用户在私有运行时环境变量中配置的共享并发上限与单工作区并发预算，严禁无节制并发扇出。
- **明确豁免**：`codex_sol_bridge` 与 `codex_image_bridge` MCP 不受本并发限制拦截。
- **认证隔离**：`OPENAI_API_KEY` 仅存用户级环境变量，严禁落明文到仓库代码、日志或测试。

## 2. 四条不可违反的硬红线

1. **分级思考强度与流式保护（`ADR-0010`）**：
   - 默认模型为 `gpt-6.3-astra`；高并发自动化批量流水线默认锁定 `high`；深度跨板终审与人工核查支持 `max`，但 `max` 档强制走 `/v1/responses` SSE 流式、严格控制低并发（`≤ 3–5` 路）与单请求墙钟上限（`480s`），失败时退避或降回 `high`。
   - 并发上限、单工作区预算与共享前缀预热策略全部由本地私有运行时配置注入，公开模板不硬编码具体账户配额。
2. **超额必排队，429 必退避**：
   - 共享槽位满载时按 FIFO 排队等待；遇到 HTTP `429` / 瞬时 `503` 必须尊重 `Retry-After` 并执行指数退避 + 抖动。
   - 遇到 `400` / `401` / `403` / `404` 立即失败上报，严禁盲目重试。
3. **非 Python / 外部 CLI 走本地并发保护代理或槽位包装**。
4. **密钥零泄漏**：严禁将 `OPENAI_API_KEY` 或 `Authorization` 头写入日志、状态文件、异常信息、测试用例或提交记录。
