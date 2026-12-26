# codex_sol_bridge — Antigravity (Gemini 4 Neon) → GPT-6.2-Sol 无损 MCP 指挥桥

零外部依赖（Node.js v24 ESM 原生实现）的通用 MCP Server，用于让 **Antigravity（Gemini 4 Neon）** 像调用原生工具一样直接指挥本机桌面端最新版 **OpenAI Codex CLI（优先动态锁定 `WindowsApps\OpenAI.Codex_*\app\resources\codex.exe`，如 `0.171.0-alpha.13.2`）** 驱动 **`gpt-6.2-sol`**，并在跨模型协作中保持**零信息衰减（无损沟通）**。

## 为什么单独封装这层桥（而不是直接调 npm 旧版 `codex mcp-server`）？

1. **锁定最新版桌面端 `codex.exe`**：桌面端 AppX 内置的 `0.171+` 原生包含 `gpt-6.2-sol` 完整模型元数据（单次仅 ~28k input tokens，且完整支持 prompt cache）；而全局 npm PATH 上的旧版 `0.146.0` 无法解析新版 `models_cache.json`，会退化模型元数据并消耗 ~4 倍 input tokens（~112k）。同时 `0.171+` 已移除 `mcp-server` 子命令，因此由本 MCP Server 封装 `exec` / `exec resume` 是最优解。
2. **UTF-8 `stdin` + 工单文件双通道（零二手转述失真）**：大段规格、日志、文件路径直接落盘为 `brief_file`（附 SHA-256 校验落盘），由本桥读取后字节级无损经 `stdin` 送入 Codex，规避 Windows 命令行长度与转义限制，同时立即关闭 `stdin` 根治 `Reading additional input from stdin...` 挂死问题。
3. **多轮原线程续聊（`thread_id`）**：`codex_sol_run` 返回 `thread_id`，后续直接用 `codex_sol_reply` 调用底层 `codex exec resume <thread_id>`，完整保留 GPT-6.2-Sol 历史上下文与 prompt cache。
4. **回执落盘与防上下文撑爆**：完整请求、JSONL 事件流、stderr、全文回复（`last_message.txt`）与结构化回执（`receipt.json`）一律落盘至 `<cwd>\.agent-tasks\_codex_sol_runs\<job_id>\`，仅向 Neon 返回精炼回执。
5. **单向防套娃与沙箱隔离**：每次派生均强制追加 `-c mcp_servers.antigravity.enabled=false`，防止 Neon ↔ Codex 双向递归死循环；默认沙箱为 `read-only`，需要 GPT-6.2-Sol 真正改代码/跑测试时显式传 `sandbox: "workspace-write"`。

## 暴露的 5 个 MCP 工具

| 工具名 | 作用 |
| :--- | :--- |
| `codex_sol_doctor` | 只读诊断当前命中的 `codex.exe` 版本/来源、配置文件与活跃任务（0 额度消耗） |
| `codex_sol_run` | 派发全新任务给 `gpt-6.2-sol`（支持 `brief_file`、`prompt`、`images`、`output_schema_file`、`sandbox`、`reasoning_effort`、`wait_ms`） |
| `codex_sol_reply` | 基于 `thread_id` 原线程继续追问、代码返修或推进下一微批 |
| `codex_sol_job_status` | 查询异步后台任务进度或阻塞等待完成并取回完整回执 |
| `codex_sol_job_cancel` | 中止仍在运行中的后台任务 |

## 推荐的“无损协作”四步范式

1. **Neon 落盘工单**：将架构约束、目标文件路径、验收命令写入 `.agent-tasks/<task>/brief.md`。
2. **Neon 派单给 GPT-6.2-Sol**：调用 `codex_sol_run(brief_file=..., cwd=..., sandbox="workspace-write", model="gpt-6.2-sol", reasoning_effort="high")`。
3. **Neon 核验真实产物**：直接读修改后的文件、`git diff` 或跑本地测试（以磁盘事实为准，不轻信口头总结）。
4. **原线程定向返修**：若发现问题，调用 `codex_sol_reply(thread_id=..., prompt="...")` 精准打回，直到全绿收口。

## 配置与全局指挥规范位置

- **全局 MCP 注册（单一事实源，跨所有工作区生效）**：`%USERPROFILE%\.gemini\config\mcp_config.json`（已注册 `codex_sol_bridge`）。
- **全局指挥 Skill**：`%USERPROFILE%\.gemini\config\skills\codex-sol-commander\SKILL.md`
- **全局触发绑定**：`%USERPROFILE%\.gemini\config\GEMINI.md`（「跨模型总控调度」节）

配置片段参考：

```json
"codex_sol_bridge": {
  "command": "C:\\Program Files\\nodejs\\node.exe",
  "args": [
    "<WORKSPACE_ROOT>\\.agents\\tools\\codex-sol-mcp\\server.mjs"
  ],
  "timeoutSeconds": 600
}
```

## 工具契约与落盘索引

以 server.mjs 的 TOOLS/inputSchema、core.mjs 的导出函数及 buildReceipt 为准。工具名固定。

| 工具 | 关键入参 → 回执 |
|---|---|
| codex_sol_doctor | {} → ok、codex_exe、codex_source、codex_package、codex_version、warning、codex_config_path、codex_config_exists、default_model、default_reasoning_effort、default_sandbox、runs_root、node_version、active_jobs_count、active_jobs |
| codex_sol_run | prompt 或 brief_file 至少一项；cwd、add_dirs、sandbox、model、reasoning_effort、images、output_schema_file、wait_ms、ephemeral、skip_git_repo_check、config_overrides、max_return_chars → job 回执 |
| codex_sol_reply | thread_id 必填；prompt 或 brief_file 至少一项；cwd、sandbox、model、reasoning_effort、images、output_schema_file、wait_ms、skip_git_repo_check、config_overrides、max_return_chars → 同上 |
| codex_sol_job_status | job_id 可省，wait_ms 默认 30000 → 指定 job 回执（内存或历史 receipt.json），省略 ID 返回 active_in_memory、jobs、runs_root |
| codex_sol_job_cancel | job_id 必填 → job_id、status、thread_id、cancelled、paths，已结束返回 already_finished；历史进程 JOB_NOT_FOUND |

run/reply 默认 wait_ms=180000，最大 540000；0 立即返回，等待到限返回 running 并以 job_status 继续。MCP 外层 content、structuredContent、isError；BridgeError 为 ok=false、error{code,message,details?}。

核心回执 job_id、mode、status、ok、thread_id、model、reasoning_effort、sandbox、cwd、codex_exe、codex_source、started_at、finished_at、elapsed_ms、exit_code、usage、final_message、final_message_chars、final_message_truncated、final_json、commands_executed、file_changes、mcp_calls、errors、warnings、events_count、last_event_type、last_event_summary、brief_file、paths。ok 仅 completed 且 exit_code=0。

实际 runs_root 默认固定 <WORKSPACE_ROOT>/.agent-tasks/_codex_sol_runs（core.mjs:DEFAULT_RUNS_ROOT，与请求 cwd 独立），每个 job_id 子目录的 request.json、prompt.txt、events.jsonl、stderr.log、last_message.txt、receipt.json 分别保存请求、完整工单、事件流、错误输出、最终原文及回执。paths 为真实文件索引。

~~~powershell
Set-Location '<WORKSPACE_ROOT>'
node --check '.agents/tools/codex-sol-mcp/core.mjs'
node --check '.agents/tools/codex-sol-mcp/server.mjs'
~~~

[E2E 联调脚本](../../../.agent-tasks/codex-sol-mcp/e2e_test.mjs) 包含真实 Codex 调用，须按实际授权运行；语法校验及 [工作区回归](../../../docs/BACKEND_INDEX.md) 可独立进行。
