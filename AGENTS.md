# Antigravity 漫剧工作流规范 — `gemini-web` 分支（Gemini 网页端 + `supervisor_server.py` 自动调用专版）

默认使用中文回复用户，除非用户明确要求使用其他语言。

## 1. 分支边界与调用模式

- **自动调用架构**：本分支面向 **Gemini 网页端（`gemini.google.com/customize/connectors`）**，通过顶层 `supervisor_server.py`（封装 `tools/supervisor_mcp` 的 OAuth 2.1 + PKCE + DCR StreamableHTTP MCP 服务）自动完成：
  - 浏览白名单工作区目录与日志（`list_workspace_files` / `inspect_job_health` / `list_workspace_activity`）
  - 立项发包与任务队列推进（`create_job` / `get_pending_jobs` / `update_job_stage`）
  - 网页端视觉直审（`web_vision_first` + `vision_probe` + `fetch_review_images`）
  - 触发 16 个白名单本地确定性脚本（`submit_local_step`：`ext_status` / `ext_validate_p1` / `ext_pack_p1_audit` / `ext_merge_p1_audit` / `ext_build_w4` / `ext_pack_p2_qc` / `ext_apply_p2_qc` / `hist_qc_frames` / `hist_qc_video` / `hist_qc_batch` / `run_unittest` / `run_sop_lint` 等）
  - 强制走本机硬门禁校验后原子落盘（`submit_review_decision`）
- **生图/生视频与合规硬边界**：
  1. 本分支已彻底剥离全部 B 类浏览器反检测、行为模拟与页面校验探测代码及规则（统一标准 `playwright` 引擎），仅保留纯 A 类防 403/WAF 客户端限流与等待规范作为参考。
  2. **`gflow`（Google Flow 生图/生视频）不接入 `supervisor_server.py` 远程操控**：网页端仅负责审图、打包、核验、门禁落盘与生成批次计划；实际本地 Flow 出图/出片由本地队列按纯 WAF/403 限流节拍独立执行。
- **第三方 API 隔离**：私有第三方 API 并发守卫留置私有主工作区按需配置；本分支默认以 Gemini 网页端原生视觉与白名单本地脚本直调为主。
- **去敏发布态**：经冻结目录安全与合规门禁校验（明细见 `BRANCH_MANIFEST.json`），不含 `supervisor.db`、公网隧道域名、密码、真实账号/邮箱/IP 或本机个人路径。

## 2. 顶层绝对红线

- **严禁任意 Shell 与绕过门禁**：`supervisor_server.py` 仅允许白名单参数列表执行，硬性拦截 `--force-local` / `--skip-gate` / `--bypass-qc` / `--no-verify`，保护 `pilot_test/` 与 `tmp/` 严格只读。
- **硬门禁强制落盘**：开启 `require_review_gate` 的任务未过 `submit_review_decision` 时严禁直接推进到 `DONE`。
- **独立配音引擎与算力栈（ADR-0011）**：唯一事实源见 `.agents/skills/voice-dubbing-studio/SKILL.md`（默认 Colab 云端 GPU 并强释卡，严禁静默降级本地；仅显式 `--compute local-gpu --approve-local-gpu` 放行白名单 `VoxCPM 2`）。
- **字幕绝对零标点红线（极致版）**：全代码树一切字幕输出（`.srt`/`.vtt`/`.ass`/FCPXML 字幕/字幕时间轴 CSV/达芬奇字幕轨/烧录字幕）严禁出现任何中英文标点与符号（含数字小数点与英文撇号，仅留文字/数字与词句间单空格），统一经 `tools/core/subtitle_contract.py` 清洗与门禁拦截；剧本与 TTS 配音台词保留标点。
