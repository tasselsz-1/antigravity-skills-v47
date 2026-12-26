# `tools/supervisor_mcp` — 网页端直接发包、GPT/SecondaryAPI 审图与自动监察服务（V2.1）

将本机工作区通过 OAuth 2.1 StreamableHTTP MCP 接入 Gemini 网页端（Ultra 额度），支持**网页端直接立项发包、浏览工作区目录、直接调用 GPT API（文本/高清多图审图/批量审图）并自动衔接 SecondaryAPI 备用通道、执行白名单本地脚本，以及经本机 V4.9 硬门禁校验落盘回流**；同时保留 AGY / 本地 0 额度推送入口。

> **`gflow`（Flow 生图 / 生视频）保留在本地 Antigravity 运行**，不由 Supervisor MCP 托管。

## 模块结构

- `config.py`：环境变量、白名单路径安全、只读目录保护（`pilot_test/`、`tmp/`）、禁止 `--force-local`、GPT/SecondaryAPI 模型及上限配置与密钥脱敏。
- `storage.py`：兼容迁移旧版 `supervisor.db`（无损保留原 OAuth 令牌），维护 `jobs`、`step_runs`、`review_logs` 与 `kv_meta`。
- `gpt_runner.py`：GPT API 执行引擎——主力 **`openai-compatible-gateway` (`gpt-6.3-astra`)** 走 `tools.openai_api_guard`（私有配置共享并发池与单工作区预算 + 429 退避）；备用 **`SecondaryAPI` (`gpt-6.1-sol`)** 走 `tools.secondary_api_guard`（独立并发池（私有配置） + **私有配置高峰窗口 硬禁发** + 非高峰测速熔断 + 单图 1MB 自动压缩 + 密钥严格隔离）。支持单次文本/多图审图、批量 JSONL 断点续跑与 `agent_board` 看板上报。
- `inspectors.py`：白名单只读目录浏览器（`list_workspace_files`）与任务健康度监察（`ext_collab`/`historical_9x16`/`libtv`/`codex_sol`/`worker_dispatch`/`gpt_task`/`vision_audit`）。
- `steps.py`：白名单 HTTP、本地子进程（`sys.executable` 参数列表）与 GPT 单次/批量后台执行器。
- `review_gate.py`：MCP `ImageContent` 视觉探针、图片自动缩放分页投喂、文本分片读取、硬门禁强校核（`enforce_qc_gate` / 防撞词 / 阻断拦截）。
- `server.py`：FastMCP + Starlette + OAuth 2.1（30 天长效令牌适配后台定时巡检）+ 19 个 MCP 工具 + AGY HTTP API。
- `client.py`：纯 stdlib 零额度统一发包与回流 CLI/SDK。

## 启动与单测

```powershell
# 启动服务（默认复用桌面已有 supervisor.db，免重绑 Gemini 网页端）
python -X utf8 -m tools.supervisor_mcp

# 运行端到端单测
python -X utf8 -m unittest discover -s tools/supervisor_mcp/tests -v
```
