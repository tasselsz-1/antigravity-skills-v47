---
name: flow-video-runner
description: "Google Flow防限流单飞锁分波生视频执行器（720p定稿+0积分1080p超分）。触发：「P4-0」「Veo/Omni生视频」「Flow生视频」「Flow自动出片」「Flow分波生视频」「第四棒生视频」「flow-video-runner」。"
---

# Google Flow 分断防限流自动生视频（`P4-0` · V2 循证版）
<!-- anchor: redlines -->

> **🛑 绝对红线（遇错即停 · 零自动重试 · 720p 原生 → ≤10s 0 积分 1080p）**：
> 1. **严禁绕过与自动重试**：严禁绕过 Google 登录/CAPTCHA；任何提交失败或提交后超时（`#1010`）**零自动重试**，先查项目记录确认是否已扣分生成，再由人工决定是否 `--retry-uncertain`。
> 2. **正片画质底线（坚决不出 `360p`）**：统一使用 **`720p` 原生生成**（仅定稿留用段做 **`1080p` 超分**：`≤ 10s` 为 **0 积分**、`11–15s` 每多 1 秒 `+1` 积分、`> 15s` 本地硬拦必报 `400`；视频 4K 仅 Ultra 且 `50` 积分起，非必要不跑 4K）。
> 3. **V2 锁死节奏与 60m 恢复自动降档（全区间随机抖动）**：
>    - **全局总闸**：跨终端单飞锁并发 `= 1`（`~/.gemini/gflow_single_flight.lock`）；合并 `10m ≤ 8 次`（60m 恢复期 `≤ 6 次`，**仅按真实生成/放大提交 `submit_tokens` 计量，参考图上传与免费建卡均不计入 10m 生成令牌窗**）；本地未发包失败（含 `exit=23`）记 `0` token；**一轮复用单 `--project` + 图复用规则**（默认复用同项目站内资产 UUID 与纯英文中性代号人物卡，减少无效 `POST /assets` 上传；仅单项目 UI 明显卡顿、拉取报错或超分失败时新建并 `register-project`）；固定干净住宅 IP 不切代理；`UTC 14:00–17:00`（`22:00–01:00 CST`）**仅限无订阅免费号**视频受限，付费订阅不受该条款限制。
>    - **日常生视频默认 + 多图 `r2v` 优先铁律**：**多图 `r2v`（Ingredients）“该用就用、宁可多等不返工”**——复杂肢体动作、多人交互、爆破/落水等物理因果、多阶段动线或跨空间锚定镜（含非主角关键因果镜）**优先走 `Omni Flash 1.2` 多图 `r2v`（`≤ 7` 图，配合同项目站内 UUID / `@CharacterName` 角色卡图复用规则）**，严禁为省 `+20s` 冷却或规避参考图张数而强降单图 `i2v` 导致返工。单波 **`--batch-size 4`**（硬上限 `≤ 5`；连续多波实战建议 `2–3` 条/波、`6–8` 条/h）、`--max-waves 1`；波内随机 **`75–105s`**（R2V `+20s` → **`95–125s`**）+ **视频 `S2S` 底线 `210s`**（`--video-s2s-gap-sec`，防 3–4s 短镜把两次提交压至 3m 内）；波间随机 **`12–15 分钟`（`720–900s`）**；每小时硬顶 **`12` 条/h**（整波 `3×4`）；默认不设 24h 次数与积分上限（`--max-per-day 0` / `--max-daily-credits 0`，官方无单日视频上限、仅短时风控记忆，按需显式传正数保底；单会话 `120`、保底留存 `100`）。
>    - **WAF 双达标恢复期自动降档（自首条探针成功起算，不因晚开机静默跳过）**：单波 **`3` 条**；波内随机 **`90–120s`**（R2V `110–140s`）+ **`S2S` 底线 `240s`**；波间随机 **`15–20 分钟`（`900–1200s`）**；每小时 **`6` 条/h**（整波 `2×3`）；合并 `10m ≤ 6`；**两阶段随机探针（第 1 条过关后间隔 `3–5 分钟` 再打第 2 条）**；视频**稳跑 `≥ 90 分钟` 且连续成功 `≥ 8` 条**（期间 `0` 次 403）自动毕业回到日常配额。
>    - **全模态统一热会话 + 禁生产冷启 + 跨模态冷却与 Chrome 启动硬闸门**：`--session-mode` 支持 `auto | daemon | warm | cold`（默认 `auto` 优先附着同 profile 跨模态共享 `daemon` [`flow_video_worker.py`](../video-recreation/scripts/flow_video_worker.py)，承载 `generate_video` / `upscale_video` / `generate_image` / `upscale_image` / `create_character` 全部 5 类操作，与 `flow_image_runner.py` 共享 `daemon start|status|stop`；无 daemon 时回退单波 `warm`）；**生产真 `gflow` 环境下彻底禁用 `--session-mode cold` 与静默回退冷启（exit `48` 硬拦，且拦截 `FlowApiClient` 内部静默重启 Chrome）**，`cold` 仅限本地测试桩，**严禁实验性 `direct_http`**。**双向跨模态切换（`image` ↔ `video`/`upscale`）硬锁 `15m`（`900s`，60m 恢复期 `30m`/`1800s`）**，**新启 Chrome 硬限 `2` 次/15m、`8` 次/日（60m 恢复期 `1` 次/15m、`4` 次/日；复用共享 daemon 消耗 `0` 次）**；**热页签满 `10` 次（随机区间 `8–10` 次）或 `60` 分钟（随机 `50–60m`）自动换新页签**（60m 恢复期 `6` 次 / `45` 分钟），**遇 403 立刻销毁被拒页签与共享 daemon 绝不复用**。`upscale` 与 `setup-characters` 优先复用健康兼容的共享 daemon（引擎或能力不匹配时以 exit `48` fail-closed，不再误杀健康 daemon 或逐卡冷启 Chrome；统一底盘总规见 [`flow-automation.md`](../../rules/flow-automation.md)）。
> 4. **通道边界**：仅自动执行 Flow 通道（`Omni Flash 1.2` / `Veo 3.1 Lite`）片段；即梦 / `Seedance` 片段自动标记 `SKIP_SEEDANCE` 跳过（由人工即梦或第三棒后置 [`libtv-video-runner`](../libtv-video-runner/SKILL.md) 补齐）；`Extend`（已于 `2026-11-05` 退役）自动阻断。
> 5. **脚本单一宿主**：全部执行脚本固定保留在 `<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/`（`flow_runner.py` / `flow_plan_builder.py` / `flow_project_index.py` / `flow_traffic_guard.py` / `flow_video_worker.py`），严禁拷贝分叉。
> 6. **`gflow-cli` 版本锚定**：已全量直迁至 **`gflow-cli 0.110.0+`**（强制锁死 `visibility=headed` + `transport=ui_automation` + 真 Chrome 通道校验，彻底移除旧版 `--headless` 与 `0.106.0` 兼容层）。
> 7. **Flow 一镜 60s 四维一致性硬锁与极简三轮包规范（`MEM-0034`）**：凡投喂或生成 Google Flow **一镜 60s**（含内置 Agent 长镜/多段连贯成片）提示词与制作包，必须：① 显式锁死画面内**人物一致**（骨相/身高比例/服化道）、**场景一致**（空间结构/家具陈设坐标/光色温）、**站位一致**（左中右/前中后景相对方位、朝向视线与 180° 轴线，严禁左右互换或瞬移）及**连贯性一致**（动作物理因果、道具前后状态与镜间顺滑承接）；② 采用**极简三轮包（Step0+Step1 融合）**——不另设独立 `Step0` 系统指令文件，将规则锁与分镜蓝图去重融合为首条消息 `Step1`，每幕仅留 `1 个彩图夹 + Step1/Step2/Step3 + 备选 Step4`；详见 [`video-prompt-writer`](../video-prompt-writer/SKILL.md)。

---

## 一、前置要求（首次 1 次，之后 Cookie 持久化复用）

1. **前置产物（跨业务线统一解耦契约 · 免等音频即可开跑 720p）**：本执行器遵循公开解耦契约 [`governance/contracts/flow-video.yaml`](../../../governance/contracts/flow-video.yaml)，支持三类上游无缝对接（与 Colab H3、LibTV 共享执行器同权并列）：
   - **视频复刻主链（`remake_v4` / `P4-0`）**：P1 + P2 静态图资归位后，执行 `batch_ops.py pack-delivery --project-root "<项目根目录>" --episode "第01集" --flow-only` 落盘 `<中间文件/在制工作区/第NN集>/第三棒_视频推流投喂总表.json` 与 `cuts.csv`，**无需苦等全部配音与九项终检**，直接启动本卡生视频（波间冷却窗内再并行补齐音频与完整 `check-delivery`）；
   - **动漫六步分叉点 3（`anime_s3` / `B3`）与独立单段验证（`standalone`）**：由 `tools/flow_video_adapter`（`python -B -m tools.flow_video_adapter stage-runner`）在隔离工作区无侵入物化 `flow_video_job.json`、`cuts.csv` 与 `第三棒_视频推流投喂总表.json`（自动剔除黑白四宫格故事板、锁 `≤6` 张纯彩图、优先 `≤10s` 折扣拆段并锁定 1/2 号生视频账号，严禁 3 号 `account_3`），随后按完全相同的 Step 1–5 流程直跑 `flow_runner.py`。
2. **账号 Cookie 与一次性传图版权确认**：
   - 未登录时由用户在终端执行 `gflow auth login --browser chrome`（登录至 Flow 编辑器主界面自动落盘独立 Profile）；
   - 新账号首次传图须在 https://flow.google.com 手动上传任意 1 张图并点击一次“图片使用权确认”弹窗（否则 `gflow` 会 0 积分停机报 `exit=27`）。

---

## 二、标准五步分波生产 SOP

```powershell
$RUNNER = "<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_runner.py"
$PROJ   = "<项目根目录>"
$EP     = "第01集"
```

### Step 1：零积分环境与限流账本自检（`doctor`）
```powershell
# 默认纯本地只读体检（不触发上游无头 Cookie 探测）；需过账本门禁联机核验认证与积分时显式加 --online
python $RUNNER doctor --offline
python $RUNNER doctor --online
```
核对 `traffic.breaker_open: false`、`chrome_channel: "chrome"`、`mcp_registered: true`（联机模式另核 `auth_status == "pass"` 与 `credits_remaining >= 100`）。

### Step 2：多 Project 台账初始化与「纯英文中性代号人物卡」建档（`sync-index` / `register-project` / `setup-characters`，0 积分减少 `POST /assets` 上传）
<!-- anchor: project_setup -->
**严禁创建含中文或真实历史公众人物姓名的人物卡**（会触发 `PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED`）；`上游资产接口` 实测 `POST /assets` 上传侧 `429` 独立计量但粘滞极强（`≥ 60 分钟`），因此 I2V/R2V 应优先复用已上传资产与角色 handle。**推荐在当前活跃 Project 下建立纯英文中性代号人物卡**（如 `RoleScoutA` / `RoleOfficerA`；`0` 积分、`0` 生成 token，且上传肖像经 `neutral_refs_cache/<sha256_12>_<stem>.png` 确定性脱敏），`r2v` 通过成对 `--reference-entity <eid> --reference-entity-name <NeutralWord>` 复用（仅保留 1 个本地 `--ref <当段首帧>`，prompt 禁 `@` 与真名）：
```powershell
# 1) 纯本地同步/初始化多 Project 索引与角色中性代号映射（0 联网）
python $RUNNER sync-index --project-root $PROJ --episode $EP --role-alias "角色A=RoleScoutA,角色B=RoleOfficerA"
# 2) 一轮复用单 --project；仅当单项目 UI 明显卡顿、拉取报错或超分失败，或 403 恢复需隔离时新建并登记：
python $RUNNER register-project --project-root $PROJ --episode $EP --project-id "<NEW_PID>" --archive-previous
# 3) 在当前活跃 Project 下建立纯英文中性代号人物卡：
python $RUNNER setup-characters --project-root $PROJ --episode $EP --project-id "<NEW_PID>" --portrait-only --only-used-in-pending --rebind-plan
```
> **🛑 建卡后强制静置隔离与禁碰 410 接口铁律**：
> 1. `setup-characters` 虽 0 积分、0 生成 token，已升级为**复用同 profile 共享热 daemon 或单批 `warm` 热会话（整批多卡仅启动 1 次 Chrome，禁止逐卡冷启）**，但仍会发传图/写请求；**建卡完成后必须静置冷却 `15 分钟`（60m WAF 恢复期强制 `30 分钟`）**，严禁建完卡紧贴着直接 `run` 视频！
> 2. **严禁调用 `gflow character rm`**（仍走 2026-10-22 已退役 `/fx/api/auth/session` 返回 `410`），也绝不可听从其报错提示执行 `reauth`（触发 `#791` 重登死循环）；如云端留有未命名半成品角色，直接忽略不引用或留待人工网页端顺手清理即可。

### Step 3：校验 V4.7 规则、生成分波落盘计划与干跑核对（`plan` + `--dry-run`）
<!-- anchor: plan_and_dry_run -->
```powershell
python $RUNNER plan --project-root $PROJ --episode $EP --batch-size 4
python $RUNNER run  --project-root $PROJ --episode $EP --dry-run
```
自动执行全部硬校验并落盘 `flow_run_plan.json` 与可视化进度看板 `flow_progress.md`：
- 合并 `cuts.csv` 权威路由（**人物细节动作/具名主角/开口走 `omni-1.2-flash`，`veo_3_1_lite` 严禁挥手等细节动作与开口、仅限纯 0 人物空镜及极简走过/背影穿过/远景静立剪影**），阻断 `>= 2026-12-05` 退役三模（`Veo 3.1 Quality` / `Veo 3.1 Fast` / `Omni Flash 1.1`）与未填占位符；
- **Handles 死律 A + 有效窗表演硬红线**：凡 `handles_trim_sec > 0.15` 或声明免尾帧，硬性禁止传入 `-e/--end-frame`；且**剧本规定的全部核心动作、情绪转折、视线切换与起势必须在 `0.0s ~ effective_duration` 有效正片窗内完成**，`handles` 余量仅允许承接自然物理惯性延续，严禁把有效表演推迟到会被裁切的 `handles` 段；
- **开口直出、灾难群体呼救豁免与防公众人物过滤**：常规**非开口人物动作镜**维持无声演戏锁闭嘴（`Lips Naturally Closed`），但**轰炸/落水/逃难等灾难远景群体危机镜豁免静音封口**，保留合理远景呼救/惊呼声景；**`Omni Flash 1.2` 开口对话/呐喊镜**100% 走原生音画直出，保留第 7 项中文普通话台词与爆发情绪，**严禁洗成闭嘴或回退对口型模型**；严禁英文提示词、`--reference-entity-name` 及直接上传参考图文件名出现真实历史公众人物姓名，所有本地上传图由 `flow_runner.py` 经工作区 `neutral_refs_cache/<sha256_12>_<stem>.png` 确定性脱敏防 `PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED`；
- **实测 Cohort 兼容与多图 `r2v` 优先**：`veo-*` 系列默认省略 `--duration`（接受 Flow 默认 8s，防 `exit=11` 0 积分拒单）；`omni-1.2-flash` 正常透传 `3–15s`（带 `-e` 硬限 `≤ 10s`）；复杂动作、多人因果与跨空间衔接镜（含无主角出镜的关键因果镜）**优先走 `omni-1.2-flash` 多图 `r2v`（Ingredients，`≤ 7` 图，配合同项目站内 UUID / 纯英文中性代号人物卡图复用规则）**，严禁为省冷却降级单图 `i2v` 返工；`r2v` 强制 `≥ 1` 参考图（Veo `≤ 3` / Omni `≤ 7`），严禁跨项目复用老 `entity_id` 或使用历史真名人物卡。

- **`--profile historical_9x16`**：Veo 省略 `--duration` 时按 `effective_gen_dur = 8.0` 算 Handles，余量 >0.15s 剥离 `-e`。主力 `video.main` 带 `-e` 硬限 ≤10s。

### Step 4：单段冒烟 → 逐波分断式生视频（`run`）
<!-- anchor: wave_run -->
- **（可选推荐）启动跨波有界热会话 `daemon`（一天仅冷启 1 次 Chrome + 页签定期换新，严禁 `--idle-timeout-sec 0` 无界常驻）**：
  ```powershell
  python $RUNNER daemon start --idle-timeout-sec 1500 --page-max-mints 9 --page-max-age-sec 3300
  python $RUNNER daemon status
  # 当天全部波次收工后手动关闭：
  python $RUNNER daemon stop
  ```
  - `--session-mode` 支持 `auto | daemon | warm | cold`（默认 `auto`）：存在健康运行中的同 profile 跨模态共享 daemon（与 `flow_image_runner.py` 互通）时自动附着复用（`0` 次新增 Chrome 启动），无 daemon 时回退单波 `warm`；**生产真 `gflow` 下禁用 `cold` 与静默回退冷启（exit `48`）**；`daemon start` 受 WAF 静默期（exit `43`）与 Chrome 冷启上限（exit `42`）门禁保护；**热页签满 `10` 次（随机 `8–10` 次）或 `60` 分钟（随机 `50–60m`）自动换新页签**（60m 恢复期 `6` 次 / `45` 分钟），**遇 403 立刻销毁被拒页签与共享 daemon 绝不复用**。
- **首集/新项目先跑 1 条冒烟验证**：
  ```powershell
  python $RUNNER run --project-root $PROJ --episode $EP --limit 1
  ```
- **确认首条成片正常后，按 V2 波次推进**（每次 `--max-waves 1`，日常单波 **`4`** 条、波内随机 **`75–105s`**［R2V `95–125s`］、波间随机 **`12–15 分钟`（`720–900s`）**、硬顶 **`12` 条/h**（默认不设 24h 次数上限）；恢复期自动降档为单波 **`3`** 条、波内 **`90–120s`**［R2V `110–140s`］、波间 **`15–20 分钟`（`900–1200s`）**、**`6` 条/h**）：
  ```powershell
  python $RUNNER run --project-root $PROJ --episode $EP --wave 1
  # 查看零联网落盘看板与下波续跑命令：
  python $RUNNER status --project-root $PROJ --episode $EP
  python $RUNNER run --project-root $PROJ --episode $EP --wave 2
  ```
- 成片自动下载校验（`> 1024B`）直落 `<中间文件/在制工作区/第NN集>/原始生成视频/segment_XX.mp4`，并在 `flow_run_state.json` 记录 `media_id`、输入图 `SHA-256` 与实际消耗积分；全局账本区分记录 `submit_tokens` / `upload_tokens`、`chrome_launches_15m` / `chrome_launches_day` 与 `session_mode`。
- **403 / 429 遇错停机与恢复纪律**：
  - **`403 Unusual Activity`**：立刻销毁被拒页签 + 首撞停随机 **`45–60 分钟`**（`2700–3600s`），冷静期解锁后进入 **`60 分钟` 恢复期**（10m `≤ 6`、页签 `6` 次/`45m`、单波 `3` 条、波内 `90–120s` / R2V `110–140s`、波间 `15–20m`、`6` 条/h）并执行**两阶段随机探针（第 1 条过关后间隔 `3–5 分钟` 再打第 2 条）**，满 `60 分钟` 自动回到日常配额；
  - **24h 内二撞 403**：强制停 **`3 小时` 彻底无线电静默**（期间连 `gflow credits` / `character list` / MCP 探活都禁止运行）。
- **冷却窗零冲突并行音频**：利用 Flow 波间冷却（`12–15` 分钟 / `720–900s`）及冷却停火期，在 **Colab 云端**并行推进 P3 音频生产（`VoxCPM 2` 48kHz 声线母本 + `IndexTTS-2.5` 心声 OS/画外旁白配音 + 可选 L4 `ACE-Step 1.5` `48000Hz / 2ch / -18 LUFS` 纯器乐配乐）并补齐 `pack-delivery` + `check-delivery`；纯 Colab 计算**绝不碰本地 Chrome 单飞锁或 Flow 网络**。

### Step 5：先 720p 代理时间线验片定稿 → 再选段 0 积分 `1080p` 替换（`upscale`）
<!-- anchor: upscale_1080p -->
- `historical_9x16` 的 720p 先过 `hist-qc-batch` 三级漏斗（L4-0 → L4-1 → L4-2），仅 `PASS` 段 0 积分升 1080p。
正片坚决不出 `360p`，统一 `720p` 过代理时间线定稿，只给最终留用片段换原生 `1080p`：
1. **720p 代理验片定稿**：720p 跑完（或半程需先听音看节奏）后，先运行 `batch_ops.py build-proxy-fcpxml --project-root $PROJ --episode $EP` 生成 `720p` 代理时间线（未拍段自动挂 P2 首帧 PNG 占位，自动挂已有 48kHz 心声/旁白与错轨配乐），导入达芬奇 21 审片；废片直接在 720p 阶段用 `--segments ... --force` 重抽。
2. **定稿后 `1080p` 替换（`≤ 10s` 为 0 积分，`11–15s` 每多 1 秒 `+1` 积分，`> 15s` 本地硬拦）**：
   - 生视频后静置 **`10 分钟`（`600s`）**（严禁与生视频并行）；
   - 单波 **`4` 条**（硬上限 `≤ 5`），波内随机 **`60–90s`**（60m 恢复期 **`80–110s`**），波间随机 **`9–11 分钟`**，每小时 **`12` 条/h**；
   - 优先复用健康且引擎兼容的同 profile 跨模态共享 `daemon`（若运行中 daemon 与显式 `--browser-engine` 不匹配则以 exit `48` fail-closed 且不误杀健康 daemon；无 daemon 时走单批 `warm` 热会话），自动备份原 720p 至 `原始生成视频_720p备份/`，并通过 **4 门禁覆盖前校验**（确认分辨率 ≥ 1080p 与音轨完整）：
```powershell
# 建议先单条验通落盘分辨率与音轨，再按 --batch-size 4 分波替换其余定稿段
python $RUNNER upscale --project-root $PROJ --episode $EP --scale 1080p --segments segment_01 --batch-size 1
python $RUNNER upscale --project-root $PROJ --episode $EP --scale 1080p --segments segment_02,segment_03,segment_04,segment_05 --batch-size 4
```

---

## 三、退出码速查与 V2 遇错停机红线（详情见参考卡）
<!-- anchor: exit_codes -->

| 退出码 | 含义 | 扣点 | V2 处置规则 |
| :---: | :--- | :---: | :--- |
| `0` | 本波/命令完成 | 正常记账 | 查看 `flow_progress.md` 进入下一波或交接 `P4A` |
| `11` / `27` | 面板无时长项 / 账号首次传图版权弹窗 | `0` | 见参考卡：Veo 保持默认省略 `--duration` / 网页端手动传 1 张图确认一次 |
| `23` | 本地 UI 选择器漂移（未发包） | `0` | 记 `0` token（不占 10m 窗口），核查面板/视图后复跑 |
| `42` | 命中 `12/h`（恢复期 `6/h`）、单次或显式 `--max-per-day` / `--max-daily-credits` 保底上限（默认无单日次数与积分上限）、**跨模态 `15m/30m` 冷却**、**Chrome 冷启上限（`2/15m`、`8/日`，恢复期 `1/15m`、`4/日`）**或 `429` 熔断 | `0` | **生成侧 `429` 全账号连坐停 `35 分钟` / 连撞 `90 分钟`**（取更长 `Retry-After`）；**`POST /assets` 上传侧 `429` 仅锁上传 `60 分钟`**（纯文生/已传资产不连坐）；**单模型日满（`PER_MODEL_DAILY_QUOTA_REACHED`）仅锁该模型至次日**，立刻可换其他模型；跨模态或冷启超限则等待或复用共享 daemon |
| `43` | `403 Unusual Activity` / CAPTCHA / 登录失效 | `0` | **立刻销毁被拒页签与共享 daemon 绝不复用**；三档状态化：**Tier 1**（首撞/毕业后偶发）停随机 **`45–60 分钟`**、**Tier 2**（探针或恢复未毕业再撞）停 **`3 小时`**无线电静默、**Tier 3**（3h 冷却后再撞或 24h 未毕业第 3 撞）停 **`24 小时`**+强制人工排障；解锁后进两阶探针（`3–5m`）+ 视频双达标恢复（`≥ 90m` 且 `≥ 8` 条） |
| `44` | 上次中断留存 `IN_FLIGHT_UNCERTAIN` / 提交后超时（`#1010`） | 待核对 | **零自动重试，先到 Flow 项目记录确认是否已扣分生成**；确认未生成再加 `--retry-uncertain` |
| `45` / `46` | 超单条 `--max-credits` 报价或账号余额低于 `100` | `0` | 检查模型/报价或补充积分后再跑 |
| `48` | 生产禁 `cold` 冷启 / 缺 uv venv Python fail-closed / 共享 daemon 引擎或能力不匹配 | `0` | 改走共享 `daemon` / `warm`，核查 `daemon status` 与 `--gflow-python`（严禁强走冷启） |

> 完整 CLI 参数、多账号 Profile、Cookie 静默保活（`gflow auth renew --all`）与异常排障详单（含 `PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED` 公众人物过滤排障）：按需读取 [`references/cli-and-troubleshooting.md`](./references/cli-and-troubleshooting.md)。

---

## 四、回盘验收与交接 `P4A`
<!-- anchor: handoff_p4a -->

1. 运行 `python $RUNNER status --project-root $PROJ --episode $EP` 确认本集所有 Flow 定稿片段均为 `DONE` / `UPSCALED`（已完成 720p 代理审片定稿并对留用段完成 1080p 替换），且 `<在制工作区>/原始生成视频/segment_XX.mp4` 均可读有效；
2. 若本集存在 `SKIP_SEEDANCE`（即梦）片段，确认已按第三棒投喂手册人工补齐，或通过第三棒后置 [`libtv-video-runner`](../libtv-video-runner/SKILL.md) 回盘至同一 `原始生成视频/` 目录；且确认第三棒完整 `pack-delivery` + `check-delivery` 九项终检已 `PASS`；
3. 全段与音频齐备后，按上游来源收口交接：
   - **视频复刻主链（`remake_v4`）**：向根主控/第四棒汇报 `≤ 10 行` 摘要（完成段数、实扣积分、账本水位），无缝转入 [`video-recreation-p4`](../video-recreation-p4/SKILL.md) 的 **`P4A`（[`p4a-colab-vsr-fcpxml.md`](../video-recreation-p4/references/p4a-colab-vsr-fcpxml.md)）**；
   - **动漫六步 B3 / 独立单段（`anime_s3` / `standalone`）**：交由 `tools/flow_video_adapter`（`concat` + `extract-qc` + `write_sealed_manifest`）完成 24fps/48kHz 物理硬切拼接、独立 `flash` 视觉质检与防篡改封板，**绝不强依赖 `video-recreation-p4` 或原地改写上游目录**。
