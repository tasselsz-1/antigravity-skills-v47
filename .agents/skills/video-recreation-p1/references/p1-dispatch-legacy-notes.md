# 第一棒微主管内部调度与按窗路由细则（迁自 video-recreation-p1/SKILL.md）

> 本文件逐字保留原 ideo-recreation-p1/SKILL.md 的 AGY 内部步数预算、蜂群定岗表与专业辅卡索引，供外协方或标准模式微主管按需引用；AGY 路由层只读派单卡 SKILL.md。

- **微主管步数预算**：目标 `12–18 步`，硬熔断 **`≤ 28 步`**；单名一线工兵 **`≤ 25 步`**，产物落盘后回传 `≤ 5 行` 路径与状态。
- **工兵派单必读契约（防少读规则）**：`swarm`/`invoke_subagent` 默认空白上下文启动，微主管派单首行必须显式传入本窗子卡与对应辅卡的精确路径，要求工兵**开工第一步先 `read_file` 后再执行**，严禁凭记忆盲干。
- **分层调度通道**：W1–W3 原生多模态看图出词与视觉盲审用精益单席位/分片 `swarm(action="add", model="<ID>", tasks=[...])` 精准指定 `Neon / Hydrogen / Carbon`（验收即 `kill`，常规高扇出并发可用 `run_workflow`）；**W4 提示词定稿后先跑本地零额度程序合稿，余下判断与对齐终检交 GPT 双通道（默认 `api`（primary） · `gpt-6.3-astra` 经 `openai_api_guard`；点名切 `codex` 并留存同集 `thread_id`；见 `sop/channels.yaml`）**。

## 二、按窗精准路由与三核定岗（严格按需单卡加载）

| 当前检查点 / 窗口 | 责任角色与模型定岗（通道） | 本窗唯一必读子卡（严禁跨窗通读） | 核心落盘与硬门禁 |
| :--- | :--- | :--- | :--- |
| **`W1_COLAB_TRANSNET_SPLIT`**（P1 窗 1；非 v3：`P1_A_CUT_AND_BIBLE`）<br/>切分与 ASR | 微主管：池 A `gemini-4-hydrogen-medium` + Colab `--gpu T4` | [`references/w1-cut-asr-storyboard.md`](./w1-cut-asr-storyboard.md) | `正片母本_CFR.mp4`、`物理切点清单.json`、`asr_transcript.json`、`*_净参考.jpg`、`1–6` 张 `1600px` 故事板；`colab_cpu_verified == true` 并 `colab stop` |
| **`W2_OPUS_BIBLE_AND_MODEL_LOCK`**（P1 窗 2；非 v3：`P1_A_CUT_AND_BIBLE`）<br/>圣经、路由、切片与 Stage A | 圣经路由：池 A `gemini-4-neon-high`（超长复杂升 `xhigh`）<br/>Stage A 词：池 A `gemini-4-neon-high`（原生多模态看图，按需备选池 B `claude-opus-5-5-medium`）<br/>Stage A 盲审：独立池 A `gemini-4-neon-xhigh`（高敏跨厂商复核可选池 B `claude-sonnet-5-5-high`） | [`references/w2-bible-routing-stage-a.md`](./w2-bible-routing-stage-a.md)<br/>按需附读：[`references/flow-routing-rules.md`](./flow-routing-rules.md) | `episode_director_bible.json`、`style_and_cast.json`、`cuts.csv`（人物细节动作/具名主角/开口走 `Omni Flash 1.2`，`Veo 3.1 Lite` 仅纯空镜及极简走过/背影/远景剪影；`verify-cuts ≥ 99.5%`）、`segment_XX.mp4`、`stage_a_visual_audit.json` |
| **`W3_MICRO_SCENE_PROMPTS_AND_AUDIT`**（P1 窗 3；非 v3：`P1_B_SCENE_DIRECT_WRITE`）<br/>微场次出词与异源双盲审 | 刀刃块（`is_golden_15s`/`is_climax`）：池 A `gemini-4-neon-high`<br/>常规块（~75%）：池 A `gemini-4-neon-medium`（按需备选池 B `claude-opus/sonnet-5-5`）<br/>1对1盲审：独立池 A `gemini-4-neon-xhigh`（高敏跨厂商复核可选池 B `claude-sonnet-5-5-high`） | [`references/w3-scene-prompts-audit.md`](./w3-scene-prompts-audit.md)<br/>执笔/盲审按需附读：[`references/flow-routing-rules.md`](./flow-routing-rules.md) | 5 维 `visual_spec` + 5 槽位英文词（固定 `Image 1 = 净源帧`）+ 双轨视频词（非开口锁闭嘴 / 开口 Omni 原生普通话直出 / 禁历史人名）+ `prompt_visual_audit.json`（显式异源 `run_id` 全单元盖戳） |
| **`W4_MERGE_TABLES_AND_ALIGNMENT`**（P1 窗 4；非 v3：`P1_B_SCENE_DIRECT_WRITE`）<br/>合稿、三表与对齐终检 | **程序先跑** → **GPT 默认 `api`（primary）**（点名切 `codex`：写盘 `workspace-write`，门禁 CLI 用 `danger-full-access` 或 AGY 轻量代跑；提示词后段首站） | [`references/w4-merge-tables-gate.md`](./w4-merge-tables-gate.md) | `Wave 1..4` `待生图帧清单.json`、《导演脚本.md》、《视频提示词.md》（同步 `当前主稿.md` SHA-256）、三表、`verify-script-alignment --require-visual-audit` |

> **按需专业辅卡（仅对应工兵读取，微主管不读）**：
> - 生图英文干净度/禁水印内核与分类补救标准（W2/W3 写词与盲审必读）：[`image-generation-quality.md`](../../../rules/image-generation-quality.md)
> - 人物四维设计/防同脸/干净度细则：[`character-scene-style/SKILL.md`](../../character-scene-style/SKILL.md)（按需查阅 [`character-face-hair-reference/SKILL.md`](../../character-face-hair-reference/SKILL.md)、[`image-style-reference/SKILL.md`](../../image-style-reference/SKILL.md)）
> - 导演脚本/分镜头表/即梦中文词格式：[`video-prompt-writer/SKILL.md`](../../video-prompt-writer/SKILL.md)
> - 极端跨集冲突或连续打回卡死会诊：按需单席位召唤池 A `gemini-4-carbon-high`（不入常态主线）。

## 三、第一棒收口交接

窗 4 通过 `verify-cuts`（独立可信终点）与 `verify-script-alignment --require-visual-audit` 后，向根主控回传 `≤ 15 行` 落盘统计与文件链接并退出；下一阶段直接触发 `video-recreation-p2`。
