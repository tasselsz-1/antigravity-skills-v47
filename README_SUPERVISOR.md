# Gemini 网页端 `supervisor_server.py` 自动调用手册（脱敏通用版）

本手册说明如何通过 `supervisor_server.py`（封装 `tools/supervisor_mcp` V2.1，OAuth 2.1 + PKCE + DCR + StreamableHTTP MCP）将本分支代码树接入 **Gemini 网页端**，实现网页端自动巡检、目录浏览、白名单本地脚本执行、视觉审图与 V4.9 硬门禁原子回流。

> - **执行边界**：`gflow`（Google Flow 生图/生视频）保留在本地按 WAF/403 客户端限流规范运行，不接入 Supervisor MCP 远程操控。
> - **通道策略**：默认以 **Gemini 网页端原生视觉（`web_vision_first` + `fetch_review_images`）** 与 **16 个白名单本地脚本（`submit_local_step`）** 为主；第三方中转 API 留置 `agy` 本地分支按需直调，本分支默认不依赖中转。

---

## 一、环境变量与启动

1. 复制 `.env.example` 为 `.env` 并填入自有配置（切勿提交 `.env` 或 `supervisor.db`）：
   - `PUBLIC_BASE_URL`：公网 HTTPS 基址（如反向代理或隧道地址 `https://mcp.example.com`）
   - `ADMIN_PASSWORD`：OAuth 网页授权确认密码
   - `AGY_INGEST_KEY`：本机 HTTP 挂单鉴权密钥（`X-AGY-Key`）
   - `SUPERVISOR_WORKSPACE_ROOT`：留空默认当前代码树根目录
   - `SUPERVISOR_ALLOWED_ROOTS`：可选附加允许访问的剧集目录（多路径以系统分隔符 `;` 或 `:` 分隔）
2. 启动服务：
   ```powershell
   python -X utf8 supervisor_server.py
   ```
3. 访问 `http://127.0.0.1:8000/health`（或公网 `/health`），确认返回 `"status": "ok"` 与 `"service": "PipelineSupervisorMCP"`。

---

## 二、挂入 Gemini 网页端

1. 打开 `https://gemini.google.com/customize/connectors` → 点击 **+ 自定义**。
2. **MCP 服务器网址**填写：`https://<你的公网域名>/mcp`（「其他设置」留空，服务内置 RFC 7591 动态客户端注册）。
3. 点击下一步跳转 `/oauth/authorize` → 输入 `ADMIN_PASSWORD` 同意授权 → 命名为 **`Supervisor`**。

---

## 三、首次自检与自动巡检口令

### 1. 首次视觉轨道探针（1 分钟）
```text
请调用 @Supervisor 的 get_supervisor_capabilities 和 vision_probe：
1. 汇报当前白名单本地步骤清单与目录状态；
2. 若能看到 vision_probe 返回的图片，读出中间 4 位数字与左右图形并调用 confirm_vision_probe 登记；看不到则传 can_see_image=False。
```

### 2. 网页端自动推进白名单步骤与硬门禁审核
```text
请调用 @Supervisor：
1. 用 get_pending_jobs 和 list_workspace_activity 检查全部待办任务；
2. 对进行中任务调用 inspect_job_health 核盘；
3. 按阶段调用 submit_local_step 执行对应白名单步骤（ext_status / ext_validate_p1 / ext_pack_p1_audit / ext_merge_p1_audit / ext_build_w4 / ext_pack_p2_qc / ext_apply_p2_qc / run_unittest / run_sop_lint）；
4. 视觉审图优先使用 fetch_review_images 直审，审核结论必须通过 submit_review_decision 过本机硬门禁原子落盘；
5. 严禁绕过门禁或推进未验收任务至 DONE，汇总通过项、NEEDS_FIX 返修项与 FAILED 阻塞项。
```

### 3. 本地向网页端队列挂单（可选）
```powershell
python -X utf8 tools/ext_collab/ext_bridge.py supervise-submit `
  --episode-dir "<单集目录>" --job-type ext_collab --stage IN_PROGRESS
```
