---
name: flow-image-runner
description: "Google Flow Ultra 0积分4x纯1K分断防WAF自动生图与按需2K/4K放大。触发：「Flow生图」「gflow生图」「Flow自动生图」「Flow 4x生图」「Flow 1x生图」「Nano Banana批量生图」「Flow 4K放大」「flow-image-runner」。"
---

# Google Flow 0 积分 `4x` 选优自动化生图（`flow-image-runner` · V2 循证版）
<!-- anchor: redlines -->

旧版 `labs.google` 会把 4 张图拆成 4 路并行请求。现行 `flow.google.com` 的 `-n 4` 使用一个批量请求。上游 0.114.0（#1775）将三款视频模型的退役日更新为 2026-12-07，工作区视频规划仍按 SOP 模型表中较早的日期拦截。

恢复期首条成功提交后，图片调度器从上次完成时间起等待 180–300 秒。热页签空闲满 600 秒时，在下次使用前回收。系统休眠的时间也计入空闲时长。 本地 `run --transport auto` 会报告传输选择和代理变量名，当前仍使用 `ui_automation + headed`。浏览器引擎使用标准 `--browser-engine playwright`（`auto` 沿用有效 SDK 配置）。

`plan` 默认按参考图分组，可用 `--no-group-by-refs` 保留输入顺序。`--project-root` 可指定 P2 参考图根目录。已立档角色（`reference_entities` / `reference_entity_names` 或 prompt `@Name` 命中档案表）自动剔除 `refs` 中冗余本地肖像并记 `meta["deduped_character_refs"]`（无剩余本地图时自动按 0 上传 `image_t2i` 路由；传 `--keep-character-local-refs` 可覆盖）。`plan` 与 `run` 获知目标 `project_id` 后自动只读查本地 `gflow.db`（同 `flow_project_id` + `sha256` + 非空 `display_name`）及 `--reuse-project-media-map`（同时支持绝对路径与 SHA-256 匹配）复用同项目站内 UUID，目标项目变化时自动恢复本地路径。`plan` 和 `run` 均支持 `--thinking-level low|medium|high`。

P2 多候选任务默认延迟回写（`--defer-commit-4x`），可显式用 `--no-defer-commit-4x` 恢复立即回写。`qc-prep` 清单含拼接图与候选编号。多候选 `PASS` 须指定 `pick_index`。失败、人工复核或回写失败会生成 `qc_review/人工复核清单.md` 与 `manual_review_queue.json`，回写失败时命令退出 1。

> **🛑 绝对红线（Ultra 5x/20x · 0 积分 · 默认 4x 4选1 · 热页签换新 · 纯 1K 交付 · 零重试 · 防 403/429）**：
> 1. **默认 `4x` 选优（支持 `--normal-count` 分级）与 Classic 硬锁**：现行新版 `flow.google.com` 下 `t2i`/`i2i` 传 `-n 4`（`4x`）仅发 **1 个 `ogiZ0b` POST + 1 次生成提交令牌**（默认 10m 8 次窗口的 `1/8`），故默认 **`--count 4`**（自动校验真 PNG 落盘、保留 `_1.._4` 并生成中文字体 2×2 选优接触表）；支持 `--normal-count 1|2` 仅对未显式指定张数的 `normal` 镜头降张数省日额（`hero` 保持 `4x`），以及 `--group-by-refs` 按参考图指纹分组吃满同 Project 上传去重（减少 `POST /assets` 粘滞 429 风险）。一律锁定 `--ui-mode classic`。
> 2. **跨模态统一共享热会话 + 彻底禁用生产冷启（禁 `direct_http`）**：`run` 与 `upscale`（2K/4K）默认 **`--session-mode auto`**，优先附着/复用与 `flow_runner.py` 共享的跨模态常驻热 `daemon`（[`flow_video_worker.py`](../video-recreation/scripts/flow_video_worker.py)，`DAEMON_IDLE_TIMEOUT=1500s`）；生产环境禁用 `--session-mode cold` 与静默回退冷启（exit 48）；热页签按空闲满 `1800s`（30m）、`55m` 总时长、按次兜底 `24` 次（恢复期 `12` 次/`45m`）执行标准标签页关闭重建回收，遇 `403` 立刻销毁页签与 daemon 绝不复用。
> 3. **零自动重试与本地未发包零扣额**：任何非零退出（含 `403` / `429` / 政策拦截 `5/41` / 上传拒单 `27` / 传输超时 `#1010`）一律**停止提交、落盘上报**。若故障仅为 `23` 或 `32`，保留同账号健康守护进程，按[共享规则](../../rules/flow-automation.md)处理强制销毁与收工。零自动重试（`#1010` 提交后超时先查项目记录确认是否已出图）；纯本地提交前失败（含 `exit 23` 或 `request_sent=False` 且未发生上传）记 **`0` token**，不占 10m 窗口与日内次数。
> 4. **共用单飞锁 + V2 随机抖动节拍 + 图复用规则 + 跨模态冷却与 Chrome 冷启硬闸门**：与 `flow_runner.py` 按生效账号共用单飞锁与双域账本（并发 `= 1`，暴露 `all_modal_day_count` / `image_day_count` / `video_day_count` / `last_modality`）；**双向跨模态切换（`image` ↔ `video`/`upscale`）硬锁 `15m`（`900s`、60m 恢复期 `30m`/`1800s`）**，**新启 Chrome 硬限 `2` 次/15m、`8` 次/日（60m 恢复期 `1` 次/15m、窗口内新增 `2` 次，滚动 24h 仍限 `8` 次；复用共享 daemon 消耗 `0` 次）**；**日常默认**采用 S2S 随机 **`60–80s`** + F2S 喘息底线 **`15–22s`**（**首条跨进程同样校验**；仅 `est_uploads > 0` 的全新未复用本地文件上传 `i2i` 额外叠加 **`+15–25s`** 上传桶缓冲以防独立 `POST /assets 429`，不扣 10m 生成令牌；工作区默认走同项目站内 UUID 复用与已去重角色引用 0 上传免缓冲），单波 **`--batch-size 6`**（`4x` = 24 张），波间随机 **`4–6 分钟`（`240–360s`）**，每小时硬顶 **`24` 次/h**（`4x` = `96` 张/h，整波 `4×6`），**合并 10m 生成令牌 `≤ 8`（仅计真实发包或待对账的 `submit_tokens`，`POST /assets` 图片上传不计入 10m 生成令牌窗、不再因多参考图张数阻断提交，`upload_tokens` 仅保留作上传通道独立观测）**；**60m WAF 恢复期自动降档（冷静期解锁后 60 分钟自动退场）**为 S2S **`80–110s`** + F2S **`20–30s`**、单波 **`5` 次**、波间随机 **`8–10 分钟`（`480–600s`）**、**`15` 次/h**、10m 压回 `≤ 6`（纯 `submit_tokens`），并执行两阶段随机探针（第 1 条过关后间隔 **`3–5 分钟`** 再打第 2 条）。**默认关闭大休（`--daily-heat-rest-every 0`，显式开启并触发时强停 daemon 前校验端点与进程身份，确认关停回执后再记大休，否则停机保留诊断）**；固定干净住宅 IP，中途绝不切代理。
> 5. **一轮复用单 `--project`（默认关闭强轮换）与恢复红线**：`run` 默认 **`--project-rotate-tiles 0`**（废除无依据的 100 tiles 强换项目，反复 `createProject` 会加重机器人特征；仅在单项目 UI 明显卡顿、拉取报错或超分失败时新建 Project）；吃 403 恢复时**只清 `flow.google.com` 站点数据**，切忌全清 Google Cookie。
> 6. **默认纯 1K 原生交付与 Stage 2A 去重坏图体检**：生图一律出原生 1K；Stage 2A 对偶发参考图雷同或损坏图自动过滤保留好图，仅 `1x` 命中或 `4x` `≥ 3/4` 多数命中才停机 `exit 49`；仅手工跑 `upscale` 时按需放大（2K `180`/日 `5` 张/波 `50–75s`；4K `100`/日 **`3` 张/波** `60–90s` 防服务端 `500`）。
> 7. **全规范事实源**：跨模态底盘见 [`flow-automation.md`](../../rules/flow-automation.md)，图片细则见 [`flow-image-generation.md`](../../rules/flow-image-generation.md)。

---

## 一、脚本架构（单一宿主：`<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/`）
<!-- anchor: script_architecture -->

| 脚本文件 | 核心职责 |
| :--- | :--- |
| `flow_traffic_guard.py` | 账号单飞锁、双域账本（含 `all_modal_day_count` / 双向跨模态冷却 / Chrome 冷启次数硬限）、V2 随机抖动 S2S/F2S 节拍、10m 窗口与 60m 恢复期降档、本地零扣额判定、双池与 403/429 分级熔断器 |
| `flow_video_worker.py` | 跨模态统一常驻热会话 TCP daemon（共用单一有头 Chrome，承载 `generate_image`/`upscale_image`/`generate_video`/`upscale_video`/`create_character`，页签定期换新、403 瞬毁、禁内部重启 Chrome） |
| `flow_session_worker.py` | 运行于 `gflow-cli` uv venv 内的单波热会话 JSONL IPC worker 与图片/放图/建卡共享 SDK 执行层（支持 `--self-test` 与 `--mock-ipc`） |
| `flow_image_adapters.py` | `generic` / `video-recreation-p2` / `anime-prompts` 适配器、静态校验、`--normal-count` 分级、`--group-by-refs` 分组与 Stage 2A 去重坏图体检 |
| `flow_image_qc.py` | CJK 中文字体 2×2 选优图、每页 `≤ 6` 张质检接触表、`1K vs 4K` 对照表与 `flow_image_progress.md` 渲染 |
| `flow_image_runner.py` | 主调度 CLI（`doctor | plan | run | qc-prep | upscale | status | reset-breaker | daemon`），串联跨模态共享热 daemon、单 Project 复用与 Stage 2A 过滤（生产禁 `cold`） |

---

## 二、五步标准生产 SOP

```powershell
$IMG_RUNNER = "<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py"
$WORK       = "<本次任务落盘目录>"
```

### Step 1：环境、认证、0 积分与单飞锁体检（`doctor`）
<!-- anchor: doctor -->
```powershell
python $IMG_RUNNER doctor
```
核对 `ok: true`、离线时 `auth_status` 与 `credits_probe` 均为 `skipped`、`image_traffic.breaker_open == false` 与今日各模型池余量（Ultra 官方日池 `500` / 共享 `1,000` / 2K `200` / 4K `200`，本地留余量 `480` / `960` / `180` / `100`，失败与安全拦截官方不扣日额）。
> **提示**：2026-10-22 起 `labs.google` 静默续期返回 HTTP 410，若登录失效或触发 `Confirm it's you`（exit `12`），请人工执行 `gflow auth login --browser chrome`；新账号首次带参考图生图前须在 https://flow.google.com 手动上传 1 张图并确认使用权弹窗（避免 exit `27`）。

### Step 2：加载适配器、静态校验与分波规划（`plan` + `--dry-run`）
<!-- anchor: plan_and_dry_run -->
- `--profile historical_9x16` 使用 `--adapter generic`，从专属首尾帧作业清单读取。
默认 `--model nano3`、`--batch-size 6`（60m 恢复期自动降为 `5`）、`--count 4`、`--fallback-policy auto`（`hero` 保 `nano3`［或显式 `nano-pro`］、`normal` 满池切 `nano2` 备池）；按需叠加 `--normal-count 1`（或 `2`）做分级抽卡、`--group-by-refs` 吃满同 Project 参考图上传去重：

- **A. 通用清单（`generic`）**：
  ```powershell
  python $IMG_RUNNER plan --work-dir $WORK --adapter generic --jobs-file <image_jobs.json> --model nano3 --aspect 16:9 --group-by-refs
  ```
- **B. 视频复刻 V4.7 第二棒（`video-recreation-p2`）**（多候选经 QC 选定后调 `batch_ops.py save-unit` 归位校验）：
  ```powershell
  python $IMG_RUNNER plan --work-dir $WORK --adapter video-recreation-p2 --jobs-file <生成批次/批次01/jobs.json> --model nano3 --fallback-policy auto --group-by-refs
  ```
- **C. AI 动漫 S2 设定图 / S3 故事板（`anime-prompts`）**（自动剥离 `CUT` 分隔线、挂 `episode.json` 参考图、故事板自动 `to-gray`）：
  ```powershell
  python $IMG_RUNNER plan --work-dir $WORK --adapter anime-prompts --source-dir <系列或epNN目录> --model nano3 --group-by-refs
  ```
- **干跑核验 CLI 参数（0 网络请求）**：
  ```powershell
  python $IMG_RUNNER run --work-dir $WORK --dry-run
  ```

### Step 3：热会话串行生图（默认 `4x`）+ Stage 2A 去重坏图检查（`run`）
<!-- anchor: run_4x -->
- **确认账号**。真实生成前，`run` 依次读取 CLI 的 `--profile`、Plan 的 `sources.explicit_profile` 和当前默认账号。三者都为空时，显式传 `--profile` 或配置默认账号后再运行。CLI 只识别首个独立 `--` 之前的账号选项，重复时取最后一个；`--profile=A` 与 `--profile A` 等价。
- **核对回执**。同一会话账号决定账本、单飞锁、daemon state、worker 与归档身份。真实 worker 的成功回执必须带非空且匹配的 `profile`；缺失或错配时，镜头进入 `IN_FLIGHT_UNCERTAIN` 等待对账。worker 实测上传回执优先。worker 或冷启动超时无回执时，在账本、任务 state 与 JSONL 中保留直接上传数加已验证 UUID 本地回退候选数。上限大于零时记 `uploads_sent=null, upload_uncertain=true`，为零时两项均为 `false`。冷启动未取得上传回执且可能已经提交时，也保留潜在回退上传数。
- **首次/新项目先跑 1 镜冒烟验证**（一轮复用单 `flow_project_id`，默认关闭 `100 tiles` 强轮换）：
  ```powershell
  python $IMG_RUNNER run --work-dir $WORK --limit 1
  ```
- **按波推进**（默认 `--session-mode auto`、页签默认上限 `24` 次（随机 `20–24` 次）/`55m`，空闲 `600s` 重装，恢复期上限 `12` 次/`45m`、403 立刻销毁绝不复用、`--max-waves 1`、日常单波 `6` 次、波间随机 `240–360s`、S2S `60–80s` + F2S `15–22s`［真本地上传 `+15–25s`］、硬顶 `24` 次/h；60m 恢复期单波 `5` 次、波间 `480–600s`、S2S `80–110s` + F2S `20–30s`、`15` 次/h、10m 压回 `≤ 6`）：
  ```powershell
  python $IMG_RUNNER run --work-dir $WORK --wave 1
  python $IMG_RUNNER status --work-dir $WORK
  ```
- **Stage 2A 去重与坏图检查**：每镜落盘校验真 PNG 文件头并比对参考图——`4x` 下仅 1–2 张雷同或损坏时自动剔除坏图并保留其余好图落盘，仅 `1x` 命中或 `4x` 中 `≥ 3/4` 命中时标 `SAME_IMAGE_SUSPECT` 并以 exit `49` 停机。

### Step 4：Stage 2B 接触表质检与 1K 定稿写回（`qc-prep`）
<!-- anchor: qc_prep -->
- `0agy` 外协审图走 `api_vision`（`gpt-6.3-astra`），`historical_9x16` 首尾帧走 `hist-qc-frames`，严禁回流 AGY `Neon High`。
```powershell
python $IMG_RUNNER qc-prep --work-dir $WORK --per-page 6
```
产出 `$WORK\qc_review\qc_page_01.png`（每页 `≤ 6` 张，已适配中文字体）与 `qc_manifest.json`（`4x` 模式直接把 `pick_grids\<job>_pick_4x.png` 喂给审图子代理并在 `qc_result.json` 写 `"pick_index": 1..4`）。将接触表派发给独立 **`Gemini 4 Neon`（`gemini-4-neon-high`）** 子代理审图输出 `qc_result.json` 后写回：
```powershell
python $IMG_RUNNER qc-prep --work-dir $WORK --apply-qc-result $WORK\qc_review\qc_result.json
```
- `PASS` 即完成 **原生 1K 定稿交付**（自动按真 PNG 覆盖主图并回调适配器落盘）；`REMEDY` 自动生成最多 1 次的 `remedy_jobs.json` 补绘，严禁无限重试。

### Step 5（可选，默认关闭）：按需 4K/2K 0 积分放大（`upscale`）
默认纯 1K 直接交付，**不执行本步**；仅当用户显式指定对核心定稿图放大时再按需调用（2K 上限 `180`/日 `5` 张/波随机 `50–75s`；4K 上限 `100`/日 **`3` 张/波** 随机 `60–90s` 防服务端 `500`，自动留存 `*.1k.png` 备份并生成 `upscale_compare\<job>_1k_vs_4k.png` 对比图）：
```powershell
python $IMG_RUNNER upscale --work-dir $WORK --scale 4k --pick 1
```

---

## 三、核心参数速查表（V2 默认值）
<!-- anchor: cli_params -->

| 子命令 / 参数 | V2 默认值 | 说明 |
| :--- | :--- | :--- |
| `--session-mode` | `auto` | `auto\|daemon\|warm\|cold`；`auto`/`daemon` 复用跨模态共享热 daemon（支持 `daemon start\|status\|stop`），`warm` 为单波热会话；**真 `gflow` 下 `cold` 与静默回退冷启一律 exit `48` 硬拦**（`cold` 仅限本地测试桩） |
| `--cross-modal-cooldown-sec` | `900` | 图像与视频双向切换冷却秒数（60m 恢复期自动翻倍 `1800s`，`0` 关闭） |
| `--max-chrome-launches-15m` / `-day` | `2` / `8` | 15 分钟与 24 小时内新启 Chrome 硬上限（60m 恢复期每 15m 限 `1` 次，窗口内新增限 `2` 次，24h 仍限 `8` 次；复用共享 daemon 消耗 `0` 次） |
| `--batch-size` (`plan`) | `6` | 日常单波 `6` 次提交（`4x`=24 张）；60m WAF 恢复期自动降为 `5` |
| `--count` / `--normal-count` (`plan`) | `4` / `0` | 默认 `4x`；`--normal-count 1\|2` 仅对未显式指定张数的 `normal` 镜头降张数省日额 |
| `--group-by-refs` (`plan`) | 开启 | 按参考图与 `@Name` 实体指纹稳定分组，吃满同 Project 去重减少 `POST /assets` 上传 |
| `--s2s-gap-sec` / `--i2i-extra-gap-min/max` | `60.0` / `15.0–25.0` | Start-to-Start 随机 `60–80s` + F2S `15–22s`（首条跨进程校验）；仅 `est_uploads > 0` 的全新未复用本地上传 `i2i` 叠加 `+15–25s` 保护独立上传桶（不扣 10m 生成令牌）；60m 恢复期自动 `80–110s` + F2S `20–30s` |
| `--max-per-hour` | `24` | 每小时硬顶 `24` 次/h（`4x`=96 张/h，整波 `4×6`）；60m 恢复期自动降为 `15` 次/h |
| `--max-recaptcha-10m` | `8` | 合并 10m 生成令牌上限 `≤ 8`（**仅计真实发包或待对账的 `submit_tokens`，`POST /assets` 图片上传不计入 10m 窗、`upload_tokens` 仅作上传桶独立观测**）；60m WAF 恢复期自动压回 `≤ 6` |
| `--page-max-mints` / `--page-max-age-sec` | `24` / `3300.0` | 默认次数上限为 `24`，每页随机 `20–24` 次，时长上限为 `55m`。空闲 `600s` 重装。恢复期上限为 `12` 次 / `45m`。轮换日志写入 stderr，指标写入 state 和 JSONL |
| `--keep-character-local-refs` / `--gflow-db` | 关闭 / 自动只读 | 默认自动剔除已立档角色冗余本地肖像 `--ref` 并只读查 `gflow.db` 按同项目 SHA-256 复用站内 UUID（支持 `--character-registry` / `--no-gflow-db-reuse` / `--reuse-project-media-map`） |
| `--wave-rest-min` / `--wave-rest-max` (`run`) | `240` / `360` | 日常波间及**跨包/跨目录/跨进程切波**均自动强守随机 `4–6 分钟`；60m WAF 恢复期自动拉宽至 `8–10 分钟`（`480–600s`），在新建项目与上传参考图前执行 |
| `--daily-heat-rest-every` | `0` | 默认关闭大休；显式传正数触发大休时 `force_stop=True` 强关共享 daemon |
| `--project-rotate-tiles` (`run`) | `0` | 默认关闭强制轮换；跨多波大批量任务建议按 ~80–100 tiles 设值（如 `80`）切清爽新 Project，防止 `所有媒体` 过载触发 `exit=32` 刷新循环（保留 `--project-rotate-every` 兼容） |

---

## 四、定时自动分波模板（推荐配合 `/schedule`）
<!-- anchor: schedule_wave -->

Google 官方 `UTC 14:00–17:00`（北京时间 `22:00–01:00`）**仅限无订阅免费号**视频受限，**付费 Ultra 账号全天任意时段均可安全生图**，无需再强制避开晚间时段（`--block-peak` 仅作可选开关，默认不开启）：

- **定时单波命令**（每 15–20 分钟运行 1 波 `4x` = `6` 次提交 / 24 张候选图，4 波/h 即达 `24` 次/h 稳态上限，跑完空转 0 请求）：
  ```powershell
  python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py run --work-dir <工作目录> --max-waves 1
  ```
- **配合 Antigravity `/schedule` 使用示例**：
  - 周期：`*/15 * * * *`（每 15 分钟触发 1 波 `4x` = 6 次提交 / 24 张候选图，含 4–6m 波间冷却天然契合 `24` 次/h 节奏）；
  - 每次触发检查退出码：为 `0` 则继续下轮，为 `43`（403/登录）或 `49`（Stage 2A 多数命中）时立刻停止调度并通知人工处理。

---

## 五、退出码与故障排查速查表（V2 遇错停机表）
<!-- anchor: exit_codes -->

| 退出码 | 触发场景 | 熔断行为 | V2 标准处置 |
| :---: | :--- | :--- | :--- |
| `0` | 本波/命令完成 | 无 | 看 `flow_image_progress.md` 进下一波、选优质检或交付 1K 定稿 |
| `2` | 静态校验失败（`count` 不在 1–4 / 参考图超限或缺失 / 实体名含空格） | 无 | 修正清单后重新 `plan` |
| 提交前首次未命中 | 网格已有目标，站内图选择器未返回对应标识 | 在原选择器等 2.5 秒复读一次，匹配后正常挂接，无需人工介入 | 查 `agy.reference_picker_recheck`，不得按标题猜选、重复上传、重发整单或缩短冷却。 |
| 多图挂接恢复 | 复读仍未命中或网格缺图 | 18 秒基础窗口，每增加一张站内图增加 12 秒，整组最多刷新一次 | 查 `migrated.existing_reference_reload`。窗口决定恢复资格，不追加固定等待。正常冷却、挂接顺序和身份校验不变。 |
| `32` | `ReferenceNotFoundError`（持续挂接失败、网格缺图或引用异常） | 最终非零退出时停发上报，保留健康会话。仅明确网格缺失时记录 `stale_media_uuids` | 先核对上传与生成回执，再按授权续跑。禁止仅凭引用缺失执行 `daemon stop`。 |
| `42` | 命中 `24/h`（恢复期 `15/h`）、日余量、**跨模态 `15m/30m` 冷却**、**Chrome 冷启上限（`2/15m`、`8/日`，恢复期 `1/15m`、窗口内新增 `2` 次、滚动 24h 限 `8` 次）**或 **`429` 自动熔断** | **生成侧全账号连坐首撞 `35m` / 连撞 `90m`**（或取 `Retry-After`）；**上传侧 `429` 仅锁上传 `60m`** | **立即停机冷却或复用共享 daemon**，绝不强绕；纯文生/已传资产不受上传通道连坐 |
| `43` | **403 `UNUSUAL_ACTIVITY`**（exit `10`）或登录过期/`Confirm it's you`（`3/8/12/14/38`） | **立刻销毁被拒页签与共享 daemon**；三档状态化：**Tier 1**（首撞/毕业后偶发）停随机 **`45–60m`**、**Tier 2**（探针或恢复未毕业再撞）停 **`3h`**无线电静默、**Tier 3**（3h 冷却后再撞或 24h 未毕业第 3 撞）停 **`24h`**+强制人工排障；解锁后进两阶探针（`3–5m`）+ 图片双达标恢复（`≥ 60m` 且 `≥ 15` 次） | 人工真 Chrome 降分/清站点数据或 `gflow auth login`，到期再跑 `reset-breaker` |
| `44` | 存在 `IN_FLIGHT_UNCERTAIN` 超时/中断（`#1010`） | 阻断续跑 | **零自动重试**，先核对本地文件与 Flow 项目历史，确认未出图再加 `--retry-uncertain` |
| `46` | `PER_MODEL_DAILY_QUOTA_REACHED`（如 `nano3` 日池用尽） | **仅隔离该模型至次日（24h 重置）** | 该模型次日自动解封；若当前账号支持 2.1，其余 `normal` 任务自动切 `nano2` 继续；或重跑 `--pool nano3_1k` |
| `47` | 内容安全政策拦截（exit `5/41`） | 标 `CONTENT_POLICY` 永久跳过 | 修改提示词/替换参考图后再加 `--force` 单独重跑（同图 2 次自动拦截） |
| `48` | 硬阻断（**生产禁 `cold` 冷启** / 缺 uv venv Python fail-closed / daemon 能力或引擎不匹配 / `11` Profile 占用 / `22` 4K 权限 / `27` 首次传图版权弹窗） | 零重试停机（本地未发包记 `0` token） | 检查 `daemon status` 与 `--gflow-python` / 关闭冲突 Chrome / 网页端手动传 1 张图确认弹窗 |
| `49` | Stage 2A 去重坏图检查（`1x` 命中或 `4x` `≥ 3/4` 与参考图雷同/损坏） | 标 `SAME_IMAGE_SUSPECT` 停机 | 强化新构图与景别动词，换词后 `--force` 单张重跑（少数中招已自动过滤保留好图） |

> **热会话专项排查**：若怀疑热会话 worker 在目标环境异常，可离线执行 `& "%USERPROFILE%\AppData\Roaming\uv\tools\gflow-cli\Scripts\python.exe" "<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_session_worker.py" --self-test` 及 `flow_video_worker.py --self-test` 校验签名与导入，并用 `python $IMG_RUNNER daemon status` 核查共享热会话状态（生产环境禁止回退 `--session-mode cold`）。
