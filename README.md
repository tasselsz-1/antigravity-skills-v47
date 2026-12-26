# Antigravity 漫剧工作流全域代码树（`main` 分支 · 通用 / 本地 Codex 脱敏可执行版）

> 状态：**经文本隐私扫描、二进制格式与内容扫描及 SHA256 冻结一致性校验（实测结果见 `BRANCH_MANIFEST.json`） · 31 个生产级 Skill · 36 节点全域代码树 · 已剥离 B 类反机器识别 · 100% 保留防 403/WAF 客户端限流与等待**

## 0. 本仓库双分支结构

本仓库将去敏后的漫剧工作流代码树拆分为 **2 个可公开分支**（私有本机实盘凭证与中转守卫绝不入库）：

| Git 分支 | 定位 | 包含内容 | 代码树索引 |
| :--- | :--- | :--- | :--- |
| **`main`**（当前分支 · `gpt` 通用版） | 本地 Codex / AGY / 云助手直接执行 | 全部 **31 个 Skill** + `governance/` + `tools/`（含 `ext_collab`、`dubbing_studio`、`flow_video_adapter`、`libtv_mcp`、`gemini_video_mcp`、`chief_steward`、`skillgov`） | `code_tree.gpt.json`（36 节点，0 悬空引用） |
| **`gemini-web`** | Gemini 网页端自动调度专版 | 在 `main` 基础上增加顶层 `supervisor_server.py` 与 `tools/supervisor_mcp/`（OAuth 2.1 + PKCE + DCR StreamableHTTP MCP，`gflow` 不入网页端远程托管） | `code_tree.gemini-web.json`（37 节点，0 悬空引用） |

## 1. 本分支定位

- **目标端**：本地 Codex / 云助手直接执行视频复刻主链（P1–P4 / Fix）、0agy 外协工具链与媒体执行器。
- **合规与客户端节拍边界**：已彻底剥离全部浏览器反检测、行为模拟与页面校验探测逻辑；默认标准 `playwright` 浏览器引擎，并将各环节冷却统一为纯客户端 `asyncio.sleep` 节拍等待（`install_gflow_client_pacing`）。
- **完整保留防 403 / WAF 客户端保护**：
  - 同账号单飞锁（并发 = 1）与账号/代理隔离（`flow_account_isolation.py`）
  - **全链路纯等待换算（零鼠标/零滚轮/零 DOM 探测）**：默认锁定标准 `playwright`（`FLOW_RUNTIME_ENV` 显式写死，避免误读全局引擎配置）；新启热会话/daemon 纯冷却 `10–16s`（图/视频 stdio warm + TCP daemon 全覆盖）、换页回收纯冷却 `12–22s`、项目页首次进入/重置纯冷却 `8.5–15.0s`、生图 `upload_reference` 与视频 I2V/R2V `_upload_via_toolbar` 上传间隔纯等待 `3.5–7.5s`（`ContextVar` 防双等）、灌词后提交前等待 `2.5–5.5s` + Python 单调时钟补足单页最小停留 `14–22s`、防高频 reload 上限（`18s`/`6.5s`）与同项目上传免反复退空；视频真含本地上传自动叠加动态缓冲 `+15/8/45s`（0 上传站内 UUID 复用 `+0s`）与 `veo-lite` `--resolution 720p` 自动防呆；生图签名 CDN 下载超时提至 `300s` 并支持最多 1 次纯 CDN 超时重试（失败保留已建 `flow_project_id` 与部分落盘产物）
  - 全部任务间区间随机等待与波次冷却（生图 S2S `60–80s` + F2S `15–22s` + 上传缓冲 `+15–25s`、`6`/波、波间 `4–6m`；视频 `4`/波、`75–105s`、R2V `+20s`、波间 `12–15m`；跨模态 `15m`/`30m`；10m `≤ 8` 纯 `submit_tokens`）
  - 最新 `v1.6.3` `Nano Banana 3`（`nano3` 原生 1K 本地 `560`/日、参考图 `≤ 14`、2K `460`/日、4K `100`/日）双池路由与站内资产 UUID / `@Name` 复用
  - 常驻热 `daemon serve`（`1500s` 守护进程空闲超时）、`1800s`（30m）热页签空闲 / `55m` 标签页标准回收、Chrome 启动频次硬限（`2/15m`、`8/日`、24h 滚动硬顶 `20/24h`）、2h 连续运行大休（生图 `20–30m` / 视频 `35–45m`）与单项目 `≤ 80 tiles` 建议
  - 429 / 403 零自动重试 fail-closed 熔断（403 三阶梯度：首撞 `45–60m`、未毕业二撞 `3h` 静默、三撞/探针再拒 `24h` 静默，解锁后双达标恢复期降档；生成 429 `35m`/`90m`；上传 429 `60m`；`exit 47/48/49/32/23`）
- **第三方 API 边界**：私有第三方 API 并发守卫保留在私有主工作区按需配置，本公开分支以本地 Codex 直控为主，不绑定任何特定外部中转供应商或账号配额。

## 2. 快速上手

```powershell
# 1. 初始化本地账号映射（推荐放在用户级 ~/.gemini/gflow_accounts_isolation.json，重建代码树不丢失；或复制为未跟踪的 flow_accounts.json）
Copy-Item .agents\skills\video-recreation\scripts\flow_accounts.example.json `
          "$HOME\.gemini\gflow_accounts_isolation.json"

# 2. 查看本分支全域代码树与可用脚本（36 节点 / 31 Skills）
python -B tools/skillctl.py tree manju
python -B tools/skillctl.py query "视频复刻"

# 3. 运行 Flow 客户端限流/熔断/隔离单测
python -B -m unittest discover -s .agents/skills/video-recreation/scripts -p "test_flow*.py"
```

## 3. 隐私与安全声明

- 本分支在冻结打包前经全量文本隐私扫描、二进制魔数/元数据/内容扫描、资产路径白名单与 SHA256 冻结一致性校验（明细见 `BRANCH_MANIFEST.json` 与 `SHA256_MANIFEST.json`），排除 `.env`、API Key、OAuth Token、SSH 私钥、本地账号/Cookie/数据库、未核实授权的本地参考原图、私人会话标识、第三方私用域名、个人目录路径与运行时状态（`.agent-tasks/`）。
- 如需接入 Gemini 网页端自动巡检与白名单脚本调度，请切换至 [`gemini-web`](../../tree/gemini-web) 分支。
