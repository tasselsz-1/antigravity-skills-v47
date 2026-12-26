# Antigravity 漫剧工作流全域代码树 — `gemini-web` 分支（Gemini 网页端 + `supervisor_server.py` 自动调用版）

> 状态：**经文本隐私扫描、二进制格式与内容扫描及 SHA256 冻结一致性校验（实测结果见 `BRANCH_MANIFEST.json`） · 31 个生产级 Skill · 37 节点全域代码树 · 已剥离 B 类反机器识别 · `gflow` 不入网页端远程托管**
>
> 如需不含 `supervisor_server.py` 的本地 Codex / 通用可执行版，请切换至 [`main`](../../tree/main) 分支。

## 1. 本分支定位

- **主入口**：顶层 [`supervisor_server.py`](./supervisor_server.py)（直接调用 `tools/supervisor_mcp/server.py`），通过 OAuth 2.1 StreamableHTTP MCP 挂入 Gemini 网页端实现自动巡检、白名单脚本推进、网页端视觉审图与硬门禁回流。
- **生图/生视频差异**：
  - 彻底剥离全部 B 类浏览器反检测、行为模拟与页面校验探测逻辑（统一标准 `playwright` 引擎）；
  - 遵循 `tools/supervisor_mcp` 红线：`gflow` 生图/生视频不由网页端 MCP 远程执行，仅保留干净的防 403/WAF 客户端等待与限流规范（`.agents/rules/flow-automation.md`、`flow-image-generation.md`）。
- **中转 API 边界**：中转 API 守卫留置 `agy` 分支按需直调；本分支默认优先使用 Gemini 网页端原生能力（`web_vision_first` + `fetch_review_images`）与白名单本地确定性脚本。

## 2. 快速启动与接入 Gemini 网页端

```powershell
# 1. 复制环境变量模板并填写自有域名、授权密码与派单密钥（勿提交 .env）
Copy-Item .env.example .env

# 2. 启动 Supervisor MCP 服务（与旧版 supervisor_server.py 入口 100% 兼容）
python -X utf8 supervisor_server.py

# 3. 运行本分支单测（Supervisor MCP + Flow 限流/熔断净版）
python -B -m unittest discover -s tools/supervisor_mcp/tests -p "test_*.py"
python -B -m unittest discover -s .agents/skills/video-recreation/scripts -p "test_flow*.py"
```

详细接入 `gemini.google.com/customize/connectors` 与左侧「已安排」定时巡检指令见 [`README_SUPERVISOR.md`](./README_SUPERVISOR.md)。
