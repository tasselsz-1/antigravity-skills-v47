# [常规改名短剧 0agy 历史详参] 视频复刻外协手册

> 适用工具包：`tools/ext_collab/`（CLI 入口 `tools/ext_collab/ext_bridge.py`，兼容 V4.9 视频复刻主链门禁）。
> **⚡ 按需分块入口（已并入主链路由，勿整读本 21KB 长手册）**：直接跑 `python tools/skill_index.py route <主链步骤或口令>` 加载当前阶段与对应 `< 5KB` 增量卡：
> - 0agy 补充总纲：`video-recreation-ext-collab/SKILL.md`（`always_allow`）
> - 历史横转竖使用 `python tools/skill_index.py route historical_9x16` 与专属六命令。
> - **0agy 根主控禁看图**。静态盲审与选优交 GPT API 视觉通道。
> - **通道更新（2026-12-16 / ADR-0010）**：`gemini-relay` 已正式弃用，所有静态审图统一切换为 GPT API 视觉通道（`openai_api` · `gpt-6.3-astra` · `openai_api_guard` 私有配置共享并发池与单工作区预算）；官方 Gemini API（纯 Gemini 4）专责原生动态视频拆解与 L4-2 分屏精检。
> 核心目标：把消耗高额推理/多模态额度的**看片写词**、**盲审**、**批量生图**与**4x 选优质检**转移到外部低成本/零积分通道，同时 **100% 沿用本地既有 V4.9 校验脚本**（零降级、零 `--force-local`、零绕过门禁）。

---

## 1. 四端协同分工与救急边界

| 终端 / 通道 | 负责环节 | 额度消耗 | 核心交付物 |
| :--- | :--- | :--- | :--- |
| **Google AI Studio** | 直看原片写导演圣经、角色/场景表（W2）与微场次 5 槽生图/双轨视频提示词（W3） | 0 AGY | `episode_director_bible.json`、`style_and_cast.json`、`scene_prompts_sXX.json` |
| **本地终端 / Flow 脚本** | P1 切分与门禁、`ext_bridge.py` 打包校验、P2 Flow `4x` 纯 1K 自动生图、P3/P4 脚本链 | 0 AGY / 0 Flow 积分 | 1K 候选图与入库主图、`qc-prep` / `remedy-prep` / `finalize` 收据 |
| **GPT API（gpt-6.3-astra）** | 常规 P1 独立盲审、P2 4x 选优、修图复检，经 `tools/openai_api_guard` | 0 AGY | 独立盲审分片、选优与质检 JSON |
| **Gemini 桌面端（备选）** | 用户点名时手工跑常规短剧审校 Skill | 0 AGY | `p1_audit_shards/*.json`、`page_XX_review.json` |
| **AGY 原生 `local`/`codex`** | **严格限定救急位**：仅承接 Flow 命中 `exit 47/43/49` 终态无图单元，或 Flow 补救轮后仍失败的少数硬骨头 | 极低（仅救急） | 消费 `fallback_jobs.json` 定点补齐缺口 |

> [!IMPORTANT]
> **红线提示**：本工具链只做打包、拼板、校验与格式桥接，**不替代、不绕过**任何既有主链脚本（`stamp-visual-audit`、`qc-prep`、`remedy-prep`、`finalize`、九项终检、母带终检）。任何门禁返回非零退出码时必须按报错原文修复，严禁篡改收据或强行跳步。

---

## 2. 一次性前置准备

### 2.1 运行环境检查

```powershell
# 确认 Python >= 3.11、Pillow 已安装、ext_bridge.py 全部 9 个子命令可用
python --version
python -c "import PIL; print('Pillow', PIL.__version__)"
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py --help
```

### 2.2 Gemini 桌面端手工备选

将以下整个目录作为原生 Skill 挂载/导入到 Windows Gemini 桌面端（保持相对路径不变）：

- Skill 目录：`<WORKSPACE_ROOT>\tools\ext_collab\gemini_skills\video-recreation-qc\`
  - `SKILL.md`（路由总表与 5 条公共铁律）
  - `references/03_p1_audit.md`（P1 独立盲审细则）
  - `references/04_p2_flow4x_qc.md`（P2 Flow 4x 选优双写、跨页防撞词与两轮救急锁）
  - `references/05_fix_diagnose.md`（单帧返修诊断规范）

挂载成功后，`pack-p1-audit` 与 `pack-p2-qc` 默认输出**轻载荷投喂包**（只含当前页 Pillow 合成图板 + 精简输入 JSON + 2 行口令）。若临时使用未挂载 Skill 的会话，在命令末尾追加 `--inline-rules`，脚本会自动把对应 `references/*.md` 原文内联进单份 Markdown。

### 2.3 随时扫描单集断点（两级断点入口）

任何时候（包括新开窗口或隔天续跑）先执行状态扫描：

```powershell
$EP = "<WORKSPACE_ROOT>\projects\<项目名>\中间文件\在制工作区\第01集"
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py status --episode-dir $EP
```

命令纯读磁盘，不改主链产物，自动写入：
- `<EP>/_ext_handoff/ext_state.json`（机器可读快照）
- `<EP>/_ext_handoff/RESUME_NOW.md`（人类/新窗一眼看清当前阶段与下一条命令）

> 对只读基准目录（如 `pilot_test/pilot_v46_p1p2`）演练时，**务必加 `--out-dir <临时目录>`** 避免向样本库写入 `_ext_handoff/`。

### OpenAI API 自动连贯审图

默认盲审后端为 `openai_api`，使用 OpenAI API 兼容 `chat/completions` 端点及共享 API 并发守卫。先在需要执行联网验收的环境检查模型与认证：

```powershell
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py doctor-openai --json
```

P1 默认逐段检查，并在同一会话上传场景连续性条带复审。默认视觉审图模型为 `gpt-6.3-astra`（SSE 流式读取），也可用 `--qc-model gpt-6.2-sol` 或环境变量 `EXT_COLLAB_OPENAI_MODEL` 自由切换。P2 自动质检会按段打包，执行逐段选优、同场景连贯复审，并调用既有双写应用流程：

```powershell
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py run-p2-qc --episode-dir $EP --batch <批次> --round 1 --json
```

`pack-p2-qc` 与 `run-p2-qc` 支持 `--group-by segment|scene|fixed`，默认 `segment`，同段首尾帧不会被拆到不同页。

---

## 3. P1 阶段：AI Studio 写词、本地门禁与备选手工盲审

### Step 3.1 P1-W1 切分与 ASR（本地终端 / Colab）

按主链 P1-W1 运行 Colab 切分与 ASR，确认落盘：
- `<原片分析>/<ep>/正片母本_CFR.mp4`、`物理切点清单.json`、`cuts.csv`、`phase1_colab_done.json`、`ref_clean_frames/`
- `<在制工作区>/<ep>/asr_transcript.json`

### Step 3.2 P1-W2 打包并投喂 Google AI Studio（写圣经与角色/场景定调）

```powershell
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py pack-w2 --episode-dir $EP
```

1. 打开 `<EP>/_ext_handoff/w2_pack/` 下的 `upload_list.json` 与 `w2_pack.md`。
2. 在 **Google AI Studio** 上传 `正片母本_CFR.mp4`、`cuts.csv`、`asr_transcript.json`（及 `w2_pack.md`），系统/首轮提示词使用 `tools/ext_collab/templates/01_aistudio_w2_director_bible.md`。
   - **视频采样帧率（FPS）自动建议**：交付台与任务卡会根据本段切镜密度、画面变化与对白/场次信息自动标注「`<场景类型>，FPS 建议 <N> 帧`」（纯文戏 `1`、文戏/常规叙事 `2`、武戏/动作 `3`、枪战/爆破或极密快切 `4`，**勿设 `24`**）；上传后点视频设置填入建议帧率并关闭 *Agentic video understanding*。
3. 将 AI Studio 输出的 JSON 保存为：
   - `<EP>/episode_director_bible.json`
   - `<EP>/style_and_cast.json`
   - Stage A 母图清单（若按 `templates/02_aistudio_w2_w3_prompts.md` 同步产出则写入对应清单）。

### Step 3.3 P1-W3 按微场次打包写双轨提示词（支持逐场次断点跳过）

```powershell
# 自动跳过已落盘的 scene_prompts_sXX.json；重打单个场次加 --micro-scene ms_01 --force
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py pack-w3 --episode-dir $EP
```

1. 打包产物位于 `<EP>/_ext_handoff/w3_packs/<ms_id>/`，内含 `upload_list.json`（自动附带 V4.9 合法 `image_refs` 3 槽白名单与多人合集路径 `角色合集缓存/合集_<角色1>_<角色2>_<肖像|主体>.png`）。
2. 在 AI Studio 配合 `tools/ext_collab/templates/02_aistudio_w2_w3_prompts.md` 逐微场次生成并落盘 `<EP>/scene_prompts_sXX.json`。

### Step 3.4 本地零成本硬门禁体检（`validate-p1`）

```powershell
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py validate-p1 --episode-dir $EP
```

自动离线拦截以下 V4.9 违规项（任一 error 返回非零退出码，先回 AI Studio 修正再送盲审）：
- 缺失 5 维 `visual_spec` 或 5 槽英文 `image_prompt`
- `image_refs` 违背 3 槽锁（`Image 2` 错放角色卡、多人镜头漏用合集卡、尾帧未锁同段首帧）
- 命中 `2026-12-05` 停服模型、`LatentSync`、公众人物真名未脱敏、Handles 尾段违规放 End Frame 或 `Hold posture`/`Hold final pose`

### Step 3.5 Gemini 桌面端 P1 独立盲审（带 `shot_id` 图板，严格 ≤ 10 附件）

```powershell
# 自动跳过已通过盲审的范围；未挂 Skill 可追加 --inline-rules
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py pack-p1-audit --episode-dir $EP
```

1. 工具用 Pillow 将 `ref_clean_frames` 拼合为带醒目 `shot_id`/帧位标签的紧凑图板（每批最多 9 张图板 + 1 份数据文件 = 严格 `≤ 10` 附件），输出到 `<EP>/_ext_handoff/p1_audit/<scope>/`。
2. 打开 **Gemini 桌面端**，按 `upload_manifest.json` 一次性拖入当前范围图板与 `audit_input.json`（或 `--inline-rules` 下的 `audit_pack_inline.md`），粘贴 `prompt_trigger.md` 的触发口令。
3. 将 Gemini 桌面端返回的 JSON 依次保存到 `<EP>/_ext_handoff/p1_audit/audit_<scope>.json`（`audit_stage_a.json`、`audit_ms_01.json` 等）。

### Step 3.6 盲审合流、本地零额度 W4 自动合稿与主链盖章

> [!TIP]
> **交付台一条龙（推荐）**：直接拖入单集目录运行 `tools\ext_collab\启动交付台.bat`（或 `ext_bridge.py desk --episode-dir $EP`），即可在 Chrome 侧边栏完成 **AI Studio 分块写词 → Gemini 笔记本/Gem 合批盲审（支持「审图设置」跨集记忆、一键 `CF_HDROP` 复制全部拼板后 `Ctrl+V` 粘贴上传、单次定向返工）→ 盲审合流后本地零额度自动生成 W4 全套三表并盖章 + `verify-script-alignment --require-visual-audit` 终检**，全程无需唤起 AGY。

命令行手工执行等效步骤：

```powershell
# 1. 合流全部盲审分片，生成独立身份的 prompt_visual_audit.json（并校验 100% 覆盖且全员 PASS）
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py merge-p1-audit --episode-dir $EP

# 2. 本地零额度确定性生成 P1-W4 全套清单、导演脚本、视频提示词（同步当前主稿 SHA-256）、三表与字幕
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py build-w4 --episode-dir $EP --json

# 3. 正式盖章（写入单元级 prompt/refs SHA-256 指纹）与全集对齐终检
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\batch_ops.py stamp-visual-audit --project-dir $PROJ --episode 第01集
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\batch_ops.py verify-script-alignment --project-root $PROJ --episode 第01集 --require-visual-audit
```

（若通过 `autopilot` 命令行运行，追加 `--auto-w4` 可在 `p1_merge` 后自动串联 `build-w4` → `stamp-visual-audit` → `verify-script-alignment --require-visual-audit`；交付台默认已开启 `auto_w4`，可在右上角「审图设置」中开关并跨集持久化。）

---

## 4. P2 阶段：Flow 0 积分 4x 生图与备选手工质检

### Step 4.1 规划批次与角色合集卡（本地终端 / Codex）

按主链 P2 先生成声线母本（Colab 48kHz）及 Stage A 母图，再运行：
- `batch_ops.py plan-batches`（产出 `<EP>/生成批次/批次XX/jobs.json`）
- `batch_ops.py build-char-sheets`（产出确定性多人合集卡 `角色合集缓存/合集_<角色1>_<角色2>_<肖像|主体>.png`）

### Step 4.2 Round 1：Flow 0 积分 4x 自动生图（纯 1K）

```powershell
$BATCH = "$EP\生成批次\批次01"
$FLOW_R1 = "$BATCH\_flow_work"
$FLOW_SCRIPT = "<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py"
$BATCH_OPS = "<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\batch_ops.py"

# 1. 生成 Flow 4x 计划（0 Flow 积分、默认纯 1K）
python $FLOW_SCRIPT plan --adapter video-recreation-p2 --jobs-file "$BATCH\jobs.json" --work-dir $FLOW_R1

# 2. 执行防 WAF 分波生图（单飞锁自动保护）
python $FLOW_SCRIPT run --work-dir $FLOW_R1
```

### Step 4.3 Round 1：打包对比图板（每单元 1 图，6 单元/页 = 7/10 附件）

```powershell
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py pack-p2-qc --episode-dir $EP --batch 批次01 --round 1
```

打包结果位于 `<EP>/_ext_handoff/p2_qc/批次01/round1/`：
- 每个单元合成 **1 张 `1920x1040` PNG**：顶部醒目 `UNIT_ID` 横幅、左列净参考帧 + Stage A 场景/角色母图、右列 Flow 4x 候选格带 `1..4` 大号水印（彻底免疫桌面端吞文件名）。
- 默认 `--per-page 6`：每页仅需拖入 **6 张 PNG + 1 份 `page_XX_input.json` = 7/10 附件**（留 3 个安全余量）。
- 命中 `exit 47/43/49` 且 0 候选图的终态受阻作业会自动标注终态提示（审图判定写 `FALLBACK_REQUIRED`），不强行要求选图。

### Step 4.4 Round 1：Gemini 桌面端逐页选优与质检

逐页操作（已落盘的 `page_XX_review.json` 下次重跑 `pack-p2-qc` 会自动跳过）：
1. 按 `round1/pack_manifest.json` 拖入当前 `page_XX/` 目录下全部对比图板 PNG 与 `page_XX_input.json`（或 `--inline-rules` 下的 `page_XX_prompt_inline.md`）；
2. 发送 `page_XX_prompt_trigger.md`（已挂 Skill 直接触发 `references/04_p2_flow4x_qc.md`）；
3. 将返回的 JSON 保存为 `<EP>/_ext_handoff/p2_qc/批次01/round1/page_XX_review.json`。

> [!TIP]
> **防撞词铁律**：每个单元的中文 `reason` 必须 `≥ 12` 字，且写出该镜**具体人物/服装 + 具体动作或表情 + 景别/构图特征**，跨页/跨轮次禁止出现模板套话或雷同评价，否则下一条命令会直接硬拦截。

### Step 4.5 Round 1：统一单次质检双写 + 入库 + 补救准备

```powershell
# 1. 跨页校验并双写：自动产出 qc_result.json + 回填大写 64 位哈希的 批次审核结论.json + Flow 兼容 remedy_flow_jobs.json
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py apply-p2-qc --episode-dir $EP --batch 批次01 --round 1

# 2. 让既有 Flow 执行器覆写 1K 主图并自动触发 batch_ops.py save-unit（落盘 初始.png 与收据）
python $FLOW_SCRIPT qc-prep --work-dir $FLOW_R1 --apply-qc-result "$FLOW_R1\qc_review\qc_result.json"
```

- **若全部 PASS 且无终态受阻单元**：直接跳至 **Step 4.8（`contact` + `finalize`）**。
- **若存在 `REMEDY` 单元**（最多 1 次 Flow 补救机会）：先跑 `remedy-prep` 写入 `<unit_dir>/补救/完整提示词.txt`：
  ```powershell
  python $BATCH_OPS remedy-prep --batch-dir $BATCH --review-json "$BATCH\批次审核结论.json"
  ```

### Step 4.6 Round 2：Flow 补救轮（使用 `remedy_flow_jobs.json`）与复审

> [!WARNING]
> `batch_ops.py remedy-prep` 产出的 `remedy_jobs.json` 是顶层裸数组，**不可直接传给 `flow_image_runner.py plan --adapter video-recreation-p2`**！请务必使用 `apply-p2-qc --round 1` 自动同步生成的包装版 **`<batch>/remedy_flow_jobs.json`**。

```powershell
$FLOW_R2 = "$BATCH\_flow_work_remedy"

# 1. 跑 Round 2 Flow 补救轮
python $FLOW_SCRIPT plan --adapter video-recreation-p2 --jobs-file "$BATCH\remedy_flow_jobs.json" --work-dir $FLOW_R2
python $FLOW_SCRIPT run --work-dir $FLOW_R2

# 2. 打包 Round 2 对比图板 -> Gemini 桌面端复审 -> 保存至 round2/page_XX_review.json
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py pack-p2-qc --episode-dir $EP --batch 批次01 --round 2

# 3. Round 2 双写合并（自动合并 Round 1 已通过项 + 跨轮次防 reason 撞词 + 保留 5 槽补救词）
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py apply-p2-qc --episode-dir $EP --batch 批次01 --round 2

# 4. 将 Round 2 选优结果入库（自动 save-unit 至 <unit_dir>/补救/补救.png）
python $FLOW_SCRIPT qc-prep --work-dir $FLOW_R2 --apply-qc-result "$FLOW_R2\qc_review\qc_result.json"
```

### Step 4.7 两阶段救急抽取（仅终态受阻或 Round 2 仍失败）

```powershell
python <WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py extract-fallback --episode-dir $EP --batch 批次01
```

**两阶段时序锁规则**：
- 若 Round 1 仍有普通 `REMEDY` 尚未跑完 Round 2 补救轮，且无终态受阻（`exit 47/43/49`）单元，命令将**非零退出拦截**，严禁跳过 Flow 补救直接烧 AGY 额度。
- 仅在以下两类情形导出 `<batch>/fallback_jobs.json`（保留 5 槽补救提示词与 3 槽参考图）：
  1. Round 1 即命中 `exit 47`（内容审核）/ `exit 43`（403 长冷却）/ `exit 49`（持续失败）且 0 候选图的终态受阻作业；
  2. Round 2 复审判定 `FALLBACK_REQUIRED` 的单元。
- 仅将 `fallback_jobs.json` 里的极少数单元交回 AGY 原生 `local` / `codex` 定点补齐并 `save-unit`。

### Step 4.8 批次收口（本地终端 / Codex）

```powershell
python $BATCH_OPS contact --batch-dir $BATCH
python $BATCH_OPS finalize --batch-dir $BATCH
```

---

## 5. P3 / P4 与单帧 `fix` 衔接

- **P3（心声/旁白 + 投喂手册 + 静态九项终检）**：全程在本地终端或 Codex（`gpt-6.2-sol`）执行主链脚本与 Colab 48kHz 云端配音（严禁本机 GPU 配音），0 AGY 主窗额度。
- **P4（生视频入库 + 超分 + FCPXML + 母带两步封板）**：Flow / LibTV 执行器与 Colab 超分全程走命令行/Codex 调度；如需 BGM 或多语翻译按需挂载主链扩展。
- **单帧定点返修（`fix`）**：将问题图 + 净参考 + Stage A 母图拖入 Gemini 桌面端，触发 `video-recreation-qc` 的 `references/05_fix_diagnose.md` 输出定向 5 槽修改词，再走单帧 Flow 补绘或定点返修脚本，最后重新 `contact` / `finalize`。

---

## 6. 两级断点续跑与排错速查

### 6.1 两级断点机制

1. **单集级断点**：`ext_bridge.py status --episode-dir $EP` 每次纯读磁盘重算 `ext_state.json` 与 `RESUME_NOW.md`，跨窗口/重启零丢状态。
2. **微场次 / 分页级断点**：`pack-w2`、`pack-w3`、`pack-p1-audit`、`pack-p2-qc` 默认自动跳过磁盘上已完成的产出文件；需要强制重打时追加 `--force`。

### 6.2 高频报错与处置速查

| 现象 / 报错 | 根因 | 正确处理 |
| :--- | :--- | :--- |
| `apply-p2-qc` 报错跨页 `reason` 重复或相似度过高 | Gemini 桌面端多页审图写出模板套话 | 让 Gemini 针对报错单元重写 ≥ 12 字具象评价（人物+动作+景别），重跑 `apply-p2-qc` |
| `apply-p2-qc` 报错补救词缺少 5 槽结构或含中文 | `REMEDY` 未按 `1)..5)` 英文五槽输出（且非 `noise_redraw`） | 回 Gemini 桌面端补全英文 5 槽 `remedy_prompt`（纯噪点才允许 `noise_redraw` 留空原词重绘） |
| `flow_image_runner.py plan` 报 `非法复刻 P2 jobs.json` | 误传 `batch_ops.py remedy-prep` 生成的裸数组 `remedy_jobs.json` | 改传 `apply-p2-qc --round 1` 生成的对象版 `remedy_flow_jobs.json` |
| `qc-prep --apply-qc-result` 在终态 0 图单元异常 | 手工往 `qc_result.json["items"]` 塞入了无候选图作业 | 用 `apply-p2-qc` 生成的 `qc_result.json`（已自动剔除终态 0 图的 `FALLBACK_REQUIRED` 项） |
| `extract-fallback` 返回退出码 1 拒绝抽取 | 存在未执行 Round 2 Flow 补救的普通 `REMEDY` 单元 | 先跑完 Step 4.6 Round 2 补救与复审，再跑 `extract-fallback` |
| `stamp-visual-audit` 报作者与审校身份相同 | `author_agent` 与 `inspector_agent` 未区分 | 默认 `aistudio-gemini` vs `gemini-desktop` 已隔离；勿手工改成同名 |
| 演练测试意外写入 `pilot_v46_p1p2` | 忘记传 `--out-dir` 或 `--ledger-path` | 测试只读样本必传 `--out-dir <临时目录>`，测 Flow `plan` 必传 `--ledger-path <临时路径>` |

---

## 7. 自动 P1 编排（官方 Gemini 视频写词与 GPT 视觉盲审）

默认用官方 Gemini 视频 API 看片写词，随后由 GPT API 独立盲审并执行本地 W4 门禁。Google AI Studio 网页写词可用 `aistudio_assist`，审图后端同样为 `openai_api`。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py doctor-api --api-model gemini-4-neon --json
python -X utf8 tools/ext_collab/ext_bridge.py doctor-openai --json
python -X utf8 tools/ext_collab/ext_bridge.py autopilot --episode-dir $EP --writer-backend gemini_api --api-model gemini-4-neon --qc-backend openai_api --qc-model gpt-6.3-astra --auto-w4 --json
```
