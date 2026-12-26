# `flow-video-runner` 参数速查、Cookie 保活与排障参考卡（V2 循证版）

> 仅在需调整限流阈值、切换 Profile、排查非零退出码或维护 Cookie 保活时按需读取。

---

## 1. 公共脚本与落盘清单

| 文件 | 路径 | 职责 |
| :--- | :--- | :--- |
| 执行主入口 | `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_runner.py` | 11 子命令：`doctor` / `plan` / `sync-index` / `register-project` / `setup-characters` / `rebind-plan` / `run` / `upscale` / `status` / `reset-breaker` / `daemon`（`start` / `status` / `stop`） |
| 热会话 Worker | `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_video_worker.py` | `warm` 单波热会话与 `daemon` 跨波常驻热会话（页签老化满 `10` 次/`60m` 自动换新、遇 403 立刻销毁绝不复用、健康探活、结构化 `request_sent` / `error_type` 上报） |
| 计划与规则校验器 | `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_plan_builder.py` | 读总表 + `cuts.csv`、调 `v41_batch_guards`、清洗提示词、按项目隔离绑定中性人物卡、分波与看板渲染 |
| 多项目索引与脱敏缓存 | `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_project_index.py` | 维护 `flow_project_index.json`（单轮复用单 Project 台账、异常新建登记、按项目隔离中性人物卡、`segment_id ↔ project_id` 跨项目超分路由）与 `neutral_refs_cache/` |
| 限流与落盘守卫 | `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_traffic_guard.py` | 原子写、跨终端单飞锁、滚动账本、403/429 分级熔断器、同图 SHA-256 二次内容过滤熔断与超分隔离冷却 |
| 全局流量账本 | `~/.gemini/gflow_traffic_ledger.json` | 跨剧集/跨终端共享小时与日调用统计及熔断状态 |
| 单集落盘五件套 + 缓存 | `<在制工作区/第NN集>/flow_run_plan.json` / `flow_run_state.json` / `flow_project_index.json` / `flow_run_log.jsonl` / `flow_progress.md` + `neutral_refs_cache/` | 计划、逐段状态（含 `project_id`/`media_id`/SHA-256）、项目索引与中性人物卡表、审计日志、可视化续跑看板及确定性脱敏缓存 |
| 成片回盘目录 | `<在制工作区/第NN集>/原始生成视频/segment_XX.mp4` | 直接对齐 `build-proxy-fcpxml` / `P4A` `build-colab` 消费入口 |
| 720p 替换备份目录 | `<在制工作区/第NN集>/原始生成视频_720p备份/segment_XX.mp4` | `upscale --scale 1080p` 覆盖 1080p 前自动留存首次 720p 备份，支持随时回滚比对 |

---

## 2. 常用 CLI 调节参数（V2 锁死默认 · 全区间随机抖动）
<!-- anchor: cli_params -->

- **V2 默认防风控水位（非特殊排查不建议调松）**：
  - `--batch-size 4`（日常单波 `4` 条，硬上限 `≤ 5`；60m WAF 恢复期自动降档为 **`3` 条**；确需放大须显式加 `--allow-large-batch`）
  - `--max-waves 1`（单次只跑 1 波即落盘收口）
  - `--max-per-hour 12`（日常硬顶 **`12` 条/h**［整波 `3×4`］，60m 恢复期自动降档为 **`6` 条/h**［整波 `2×3`］；传 `0` 显式关闭）
  - `--max-per-day 0`（默认 `0` 关闭，Google Flow 官方无单日视频次数上限、仅短时风控记忆，按需传正数作本地防过度保底；底层与生图共用 WAF 生成令牌墙 **`≤ 8` 次 / 10 分钟**［恢复期压回 **`≤ 6`**，**仅计真实生成/放大提交 `submit_tokens`，参考图上传不计入 10m 生成令牌窗**］）
  - `--max-session-credits 120` / `--max-daily-credits 0`（默认 `0` 关闭，Google Flow 无单日积分上限，按需传正数启用自选预算） / `--min-remaining-credits 100`
  - `--cooldown-min 75 --cooldown-max 105`（日常波内随机 **`75–105s`**，R2V 自动 `+20s` → **`95–125s`**；60m WAF 恢复期自动降档为 **`90–120s`**，R2V **`110–140s`**；**复杂动作/因果/跨空间镜优先直接用多图 `r2v`，宁可多等 `+20s` 冷却也不强降单图 `i2v` 返工**）
  - `--wave-rest-min 720 --wave-rest-max 900`（日常波间随机 **`12–15 分钟`**；60m WAF 恢复期自动拉宽至 **`15–20 分钟` / `900–1200s`**，仅 `--max-waves > 1` 时生效）
  - `--block-peak`：默认关闭。Google 官方 `UTC 14:00–17:00`（北京时间 `22:00–01:00`）**仅限制无订阅免费号**生成视频，付费 Ultra 账号不受此条款限制；仅使用免费号时按需开启 `--block-peak`（命中返 `exit=42`）。
  - `--session-mode auto`（可选 `auto` / `daemon` / `warm` / `cold`）与 `daemon start|status|stop`：复用同一 Chrome 热会话减少冷启；**热页签用满 `10` 次（随机区间 `8–10` 次）或 `60` 分钟（随机 `50–60m`）自动换新页签**（60m 恢复期 `6` 次 / `45` 分钟），**遇 403 立刻销毁被拒页签绝不复用**；账本对 `warm_reused` / `daemon_reused` 不记 Chrome 冷启计数。
- **时长与账号 Cohort 兼容**：
  - 默认策略：`veo-*` 自动省略 `--duration`（兼容多数账号 Flow 面板无 Veo 时长行，实测默认出 8s `1280×720 @ 24fps`）；`omni-1.2-flash` 正常透传 `--duration 3..15`。
  - `--pass-veo-duration`：仅当确认该账号 Flow 面板对 Veo 显示时长行时启用。
  - `--omit-duration`：若账号连 Omni 也无时长行，所有模型统一采用 Flow 默认长度。
- **定点选段、1080p 超分替换与强制重跑**：
  - `--segments segment_02,segment_05`（或简写 `02,05`，自动标准化）：仅对指定定稿片段执行 `run` 或 `upscale`；
  - `upscale --scale 1080p --segments <定稿列表> --batch-size 4`：正片坚决不出 `360p`，统一 `720p` 原生出片后按定稿段升级 `1080p`（**`≤ 10s` 为 0 积分，`11–15s` 每多 1 秒 `+1` 积分，`> 15s` 本地硬拦必报 `400`**），自动按 `flow_project_index.json` 的 `segment_projects` 精确路由至该段归属 Flow Project；
    - **热会话与引擎**：默认 `--session-mode auto`（采用 `playwright` 热会话抓取主世界 blob）；
    - **源时长与 4 门禁覆盖前校验**：执行前校验源片段时长 `<= 15s`；覆盖 `原始生成视频/segment_XX.mp4` 前自动备份原 720p 至 `原始生成视频_720p备份/`，并通过 **4 门禁校验**（目标 1080p 分辨率 `≥ 1080p`、音轨存在性/完整性、有效时长、文件体积）；
    - **V2 超分节拍与隔离冷却**：生视频后强制静置 **`10 分钟`**（`--upscale-post-video-cooldown 600`）；单波 **`4` 条**（硬上限 `≤ 5`），波内随机 **`60–90s`**（60m 恢复期 **`80–110s`**），波间随机 **`9–11 分钟`**，每小时 **`12` 条/h**；首次建议先 `--segments segment_01 --batch-size 1` 单条验证后再 `--batch-size 4` 分波替换；
  - `--force`：重跑已标记 `DONE` 的片段（默认自动跳过）；
  - **图复用规则（同项目 UUID + 纯英文中性代号人物卡）与 `rebind-plan`**：全工作区默认优先走**同项目站内资产 UUID 复用 + 纯英文中性代号人物卡**而非重复上传本地图；严禁创建含中文或真实历史公众人物姓名的人物卡；推荐在当前活跃 Project 运行 `setup-characters --portrait-only --only-used-in-pending --rebind-plan` 建立按项目隔离的纯英文中性代号人物卡（`0` 积分、`0` 生成 token，经 `neutral_refs_cache/` 脱敏上传），`rebind-plan` 可纯本地原地重绑未完成段而不破坏定制字段；
  - `--project-id <id>` / `--project-name "<标题>"`：一轮任务默认**复用单 `--project`**（`gflow-cli` 警告反复 `createProject` 加重机器人特征）；仅当单项目 UI 明显卡顿、拉取报错或超分失败时新建 Project 并执行 `register-project`；
  - `--profile <name>`：多账号场景下指定 `gflow` Profile 名。

---

## 3. Cookie 持久化与静默保活

- **持久化目录**：Windows 默认落盘在 `%LOCALAPPDATA%\ffroliva\gflow-cli\profile_<name>\`（独立 `--user-data-dir`，与日常 Chrome 隔离不互顶）。
- **为什么不能直连日常已开 Chrome**：Google Flow 后端拒绝外部暴露 CDP 调试端口的 Chrome，且 Windows Chrome 运行时锁定加密 `Cookies` 库；因此固定采用 `gflow` 独立 Profile。
- **静默保活（0 积分、无弹窗）**：间隔几天怕会话老化时运行：
  ```powershell
  gflow auth renew --all
  ```
- **会话彻底失效（密码修改 / 退出全部设备 / 风控复核）**：人工重跑一次 `gflow auth login --browser chrome` 直至进入 Flow 编辑器主界面，随后执行 `python flow_runner.py reset-breaker`。

---

## 4. 线上实测常见故障速排（V2 遇错停机表）
<!-- anchor: troubleshooting -->

1. **`exit=11`（`charged: "no"`，`omit --duration`）**：当前账号面板该模型无 Duration 行；确认未加 `--pass-veo-duration`，若是 Omni 触发则加 `--omit-duration` 重新 `plan`。
2. **`exit=27`（`MediaUploadRejectedError`，`charged: "no"`）**：账号首次传图弹出一次性版权/免责条款框；人工登录 https://flow.google.com 手动上传任意 1 张图片并点击确认条款一次即可永久解除。
3. **`exit=42`（频次上限或 `429` 熔断，严禁强绕）**：
   - **生成侧 `429`**（`USER_REQUESTS_THROTTLED` / `USER_QUOTA_REACHED`）：**全账号所有模型连坐**，首撞停 **`35 分钟`** / 连撞停 **`90 分钟`**（若响应头 `Retry-After` 更长取大值），切勿切到生图或超分继续顶；
   - **上传侧 `429`**（`POST /assets` 触发）：独立通道限流但极粘滞，**仅锁上传通道 `60 分钟`**（纯文生或已传资产任务不连坐，盲重几乎无效）；
   - **`PER_MODEL_DAILY_QUOTA_REACHED`**：**仅锁该模型至次日**，可立刻改换其他模型继续。
4. **`exit=43`（鉴权/CAPTCHA/403 手动熔断）**：先人工确认账号状态或完成登录，再运行 `python flow_runner.py reset-breaker` 复位。
5. **`exit=44`（`IN_FLIGHT_UNCERTAIN` / 提交后超时 `#1010`）**：**零自动重试**；先在 Flow 网页端项目历史确认该段是否已扣分出片（若已出片直接手动下载至 `原始生成视频/segment_XX.mp4` 避免双扣；确认未生成再加 `--retry-uncertain`）。
6. **`PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED` / `PUBLIC_ERROR_IMAGE_FILTERED`（内容/公众人物安全过滤，`charged: "no"`）与同图 2-strike 防护**：
   - 均归类为 `CONTENT_POLICY`（非 WAF 封控），零自动重试；
   - 处置：① 将提示词中的历史人名洗词为客观外貌/服化描述；② 严禁使用含中文或历史真名的人物卡，改用纯英文中性代号人物卡或纯脱敏 `--ref`；③ 确保上传图经 `neutral_refs_cache/<sha256_12>_<stem>.png` 后重跑该单段；
   - **同图 SHA-256 连续 2 次熔断保护**：同一输入图 SHA-256 在 24h 内连续命中 `CONTENT_POLICY` 达 `2` 次即硬拦截（`EXIT_CONTENT_POLICY=47`）；请换图或人工核实后执行 `reset-breaker` 解除。
7. **`exit=23`（`UiSelectorDriftError`，`charged: "no"`）**：本地提交前 UI 选择器漂移未发包，记 **`0` token**（不占 10m 窗口），核查 Flow 面板后复跑。
8. **`setup-characters` 上游 Bug（`migrated_character.py:_settle` 超时）与 `character rm` 410 退役接口**：
   - `gflow-cli v0.110.0+` 的 `migrated_character.py:_settle` 捕获范围仍较窄，`flow_runner.py` 在 `auto` 模式下继续为 `character create` 子进程切 `playwright` 规避；
   - **建卡后强制静置隔离**：建完卡默认冷却 **`15 分钟`（60m 恢复期 `30 分钟`）** 方可启动视频 `run`；
   - **严禁调用 `gflow character rm`**：该命令仍走已退役的 `/fx/api/auth/session` 返回 `410`，且严禁按其提示 `reauth`。
   - **上游非提交辅助重试与代理核对提示（已获批例外）**：`gflow-cli 0.110.0` 包内存在 3 处非核心生成/超分提交链的辅助重试（`services/reference_uploads.py:75` 缓存参考图提交前重传、`migrated_character.py:1019` 角色创建重试、`auth/verification.py:232` 鉴权网络/429/503/504 重试），在冷却期统一由前置本地熔断阻断；上线前务必确认 `HTTP_PROXY`/`HTTPS_PROXY`（约束 `gflow` HTTP）与 Windows 系统代理 / `GFLOW_CLI_BROWSER_PROXY`（约束 Chrome）指向同一既有出口，且清零 `ALL_PROXY`。
9. **`PUBLIC_ERROR_UNUSUAL_ACTIVITY`（WAF 403 销毁页签 + 分级处置）**：
   - **立刻销毁被拒页签绝不复用**（`FLOW_TIPS.md` 实证被拒页签 20m 后仍拒签，而新页签立即通过）；
   - **首撞 403**：停随机 **`45–60 分钟`**（`2700–3600s`），冷静期解锁后进入 **`60 分钟` 恢复期**（10m `≤ 6`、页签 `6` 次/`45m`、单波 `3` 条、波内 `90–120s`/R2V `110–140s`、波间 `15–20m`、`6` 条/h）并执行**两阶段随机探针（第 1 条过关后间隔 `3–5 分钟` 再打第 2 条）**，满 `60 分钟` 自动回归日常配额；
   - **24h 内二撞 403**：强制停 **`3 小时` 彻底无线电静默**（期间连 `gflow credits` / `character list` / `project list` / MCP 探活都禁止），并核查固定干净住宅 IP 是否污染（切忌中途切换代理节点）。
10. **Antigravity MCP 辅助只读工具**：已全局注册 `gflow` MCP，零积分探活可直接调用 `gflow_auth_status`、`gflow_get_credits`、`gflow_list_models`、`gflow_list_projects`；正式批量生视频仍统一走 `flow_runner.py`（WAF 无线电静默期间同样禁止探活）。
