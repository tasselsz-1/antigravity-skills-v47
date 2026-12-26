# 视频复刻 SOP 唯一变更日志（CHANGELOG）

> 本文件为视频复刻 SOP 体系唯一事实源变更日志（位于 `sop/CHANGELOG.md`）。
> 历史散落于 `character-scene-style/references/version-history.md` 与 `video-prompt-writer/references/version-history.md` 的全部更新记录已完整并入本文件，旧文件保留为只读归档并标注迁移入口。

---

## V4.9 补丁 · 官方 Gemini 4 紧耦合省费降时延架构与 7 项账单事故全盘整改（2026-12-06，已同步镜像）

- **7 项 API 账单与规范漏洞闭环**：新增跨进程官方 Gemini 全局用量账本与调用前熔断（`tools/ext_collab/official_gemini_ledger.py` → `~/.gemini/official_gemini_usage.jsonl`，默认日上限 `$10` / 单集 `$4`，三入口接入 + `ext_bridge.py video-eye budget`）；旧 `ext_autopilot.py` / `p1_repair.py` / `ext_desk.py` 下调默认 `low` 分辨率 + `medium` 思考 + `flex` 档位并启用前缀缓存，运行时硬拒已弃用 `gemini_relay`（旧偏好自动迁移至 `openai_api`），历史片 `shots_manifest.json` 禁止走旧 `autopilot` 官方直连写词；`tools/secondary_api_guard` 锁死北京时间 `configurable_peak_window` 不可通过环境变量缩减/清零，高峰期禁止 `reset_degraded()`；清扫 `.agents/agents/video-recreation-commander/agent.md` 旧中转/2 并发残留。
- **Gemini 4 紧耦合生产架构落地**：按官方 1M 全窗口平价与隐式缓存（`≥ 4,096` 输入 / `≥ 2,050` 多轮增量）校正 L2+L3 为 `resolution="high"`（280 tok/帧）吃满 95% 星形缓存；`video_eye.py` / `historical_9x16.py` / `ab_split_qc.py` 接入离线真 `service_tier="flex"` 5 折（禁静默切 `standard`）、L1/L2 底座 + L3 增量本地 0 成本拼装、Flow `prelocked_engine` / `veo_end_frame_stripped` 预耦合、`--scene-workers 3 --star-workers 3 --resume` 双层并发续跑、44h `file_uri` 保活至 `p4.b` 封板；新增 `hist-patch` 单镜微创补写闭环（`FRAME_DEFECT` 硬拦退回 P2、2 轮止损、`v2` 原子写回）；`ab_split_qc.py` 新增 L4-1 高分非高危直通阀（`--force-l4-2` 可关闭）、AI 分屏 720p CRF 23 `-an` 轻量化、`--keep-audio-for-lipsync` 显式开关与 `--qc-workers 3` 并发。
- **规则单源同步**：去重并入 `.agents/rules/{gemini-api-boundaries,historical-remake-9x16}.md` 与 `profile-16x9-to-9x16-{p1,p2,p4}.md`（全卡 `< 6 KB`）。

---

## V4.9 封板 · `--profile historical_9x16` 两轮终审定型与代码/镜像同步（2026-12-05，已发布镜像）

- **后端代码与单测闭环**：`tools/ext_collab/historical_9x16.py` 统一 L1/L2/L3 `["frames", "audio"]` 与 `recommended_video_engine`/`recommended_engine` 双键自动导出 `native_speech=True` + `audio_strategy="SKIP_FLOW_OMNI_NATIVE"`；`tools/ext_collab/ab_split_qc.py` 新增 `run_l4_0_local_preflight()`（放行 720p/1080p 9:16 与低照度暗夜微动，失败零调用短路 `RETRY_VIDEO`）；`flow_plan_builder.py` 修复 Veo 默认省略 `--duration` 实出 8s 时 Handles 死律 A 漏剥 `-e` 尾帧问题并保护 Omni 禁切镜/禁字幕与原生对白词；同步补全单测并通过全量回归（`tools/ext_collab/tests` 288 项 + `test_flow_plan_and_runner.py` 37 项 + `verify_all_fixes.py` 23/23 + `run_remaining_v44_v47.py` 43/43）。
- **规则与全链路 SOP 定稿**：`.agents/rules/gemini-relay-limits.md` 正式更名为 `.agents/rules/gemini-api-boundaries.md`（不留桩）；全仓清除 `gemini-relay` 旧并发口径（统一 `GPT API 20 并发`）、淘汰模型（`gemini-2.5*`/`3.8*`/`3.5*`）与 `chrome_gemini` 残留；对齐 `p4.0` 单一脚本宿主路径、`video-recreation-qc` 硬隔离框及 `03_p1_audit.md` 字符预算；`sop/deprecated.yaml` 增补 3 条禁用词守卫。
- **镜像同步封板**：经 `sop_release.py` 原子构建并刷新 `release/antigravity-skills-v49/` 与 `SHA256_MANIFEST.json`，`sop_lint.py` 达成 `0 Error` 且 `C01=0`。

---

## V4.9 补丁 · 0agy 双流派补充并入主链路由与分块瘦身（2026-12-05，已并入封板镜像）

- **不另立平行路由，直接补入现有 12 条主链路由**：保持 `video-recreation/index.yaml` 唯一 12 条主链任务（`p1.w1..p4.b` + `vr.fix`），将 `video-recreation-ext-collab/SKILL.md` 加入 `always_allow`，并确立 `0agy` 外协双流派结构——**流派 A `16:9 → 9:16`（`--profile historical_9x16` 已落地）**与**流派 B `16:9 → 16:9`（预留空位 `profile-16x9-to-16x9.md`）**。
- **多余合并 + 按主链阶段分块防读大**：合并重复通道/红线说明进超薄 `video-recreation-ext-collab/SKILL.md`（`< 5KB`），将 `16:9→9:16` 增量能力按主链精准拆分为 3 张 `< 5KB` 分块卡挂入对应路由 `linked`：`profile-16x9-to-9x16-p1.md`（`p1.w1..w4`：`hist-cut` + 纯 Gemini 4 星形缓存 `video_eye`/`gemini_video` MCP + Veo/Omni 提示词分化）、`profile-16x9-to-9x16-p2.md`（`p2.waves`/`p2.qc`/`vr.fix`：去平光 + 首尾锚定 + `hist-qc-frames` `gpt-6.2-astra` 硬门禁）、`profile-16x9-to-9x16-p4.md`（`p4.a`/`p4.b`：`ab_split_qc` 等高分屏 + L4-1/L4-2 双层质检）；精简 `.agents/rules/historical-remake-9x16.md` 至 `< 5KB`。
- **淘汰 `gemini-relay` 与并发口径全局对齐**：统一清理 `index.yaml`、`sop/registry.yaml`、`sop/channels.yaml` 与 `video-recreation` / `p1` / `p2` / `fix` 派单卡残留的 `gemini_relay_vision` 与旧“2 并发”口径，静态审图外协主力锁定 GPT `api_vision`（`gpt-6.2-astra` · `tools/openai_api_guard` 20 并发）；刷新 `ROUTING_TABLE.md` 与 `video-recreation/SKILL.md` 自动区块。

---

## V4.9 补丁 · 多方协作派单卡改造与路由接入（2026-12-04，已并入封板镜像）

- **任务级路由接入**：补全 `.agents/skills/video-recreation/index.yaml`（12 条 `tasks`：`p1.w1..w4` / `p2.voice` / `p2.waves` / `p2.qc` / `p3.delivery` / `p4.0` / `p4.a` / `p4.b` / `vr.fix`），每条绑定 `channel: {standard, ext}`（与 `sop/channels.yaml` 一致）；补入 `always_allow`（`video-recreation/SKILL.md`、`index.yaml`）与 `members`（`video-recreation-ext-collab`），共享执行器一律置入 `runners` 防 D5 跨业务线误锁；原子展开斜杠触发词（`Wave 1..4`、`第四棒A/P4A`、`第四棒B/P4B`）。
- **六棒 `SKILL.md` 改为轻量化派单卡**：`video-recreation`、`video-recreation-p1`、`video-recreation-p2`、`video-recreation-p3`、`video-recreation-p4`、`video-recreation-fix` 正文统一改为「输入 / 执行方 / 派单命令 / 回收产物 / AGY 门禁 / 细则链接」派单卡，AGY 仅负责路由、`agy_exclusive` 单步中继、门禁核验与上报；全部原有长篇执行细则逐字无损迁至对应 `references/`（`root-dispatch-details.md`、`p1-dispatch-legacy-notes.md`、`p2-backend-and-dispatch-details.md`、`p3-execution-details.md`、`p4-profiles-and-routing-details.md`、`fix-5step-surgery-details.md`）；修复 `fix` L11 写死默认 `codex` 矛盾并对齐 `channels.yaml`。
- **50KB 超大参考文档主题拆分**：`character-scene-style/references/视频提示词编写规则.md`（50.8KB → 4 卡 `prompt-01..04` + 1.56KB 索引页）与 `项目基本结构以及规则.md`（50.0KB → 5 卡 `project-01..05` + 1.58KB 索引页）零删减拆分并登记进 `index.yaml` `linked`，全仓历史链接 0 断链。
- **全量校验**：`skill_index.py route` 全部 12 条 task_id 与代表口令 100% 命中、`sop_lint.py --fix` 0 Error（C02–C13 零错误）、`tools/hooks/test_read_budget_gate.py` 21 tests 全绿。

---

## V4.9 补丁 · 审图与盲审全面切换 Gemini 4 Neon（2026-12-03，已并入封板镜像）

- 移除复刻 SOP 全链路与规则中的 `Gemini 4 Hydrogen`（`4hy`）审图/视觉审校配置：P2 持图双检、`fix` 视觉诊断与复检、`flow-image-runner` 接触表质检、W4 `.xlsx` 渲染看图、参考库看图核验及全局 `swarm-dispatch` `review` 岗统一改用 `gemini-4-neon-high`。
- P1 W2 Stage A 盲审与 W3 1 对 1 视觉盲审（及 `fix` 步骤 4 同步对 `gemini-4-neon-high` 改词执行 `stamp-visual-audit` 时）改用 `gemini-4-neon-xhigh`，与执笔 `gemini-4-neon-high`/`medium` 天然保持 `author_agent != inspector_agent` 且强制独立席位 `author_run_id != inspector_run_id`。
- Root / P1-W1 调度与 AGY 独占工具轻量中继继续保留 `gemini-4-hydrogen-medium`；同步刷新 `sop/channels.yaml`、`ROUTING_TABLE.md` 与 `video-recreation/SKILL.md` 自动区块。

---

## V4.9 补丁 · 三层分流联动（2026-12-03，已并入封板镜像）

- 新增 `sop/channels.yaml` 作为「L1 程序优先 → L2 GPT 双通道（默认 `api`（primary） · `gpt-6.2-astra`，点名切 `codex`）→ L3 标准/外协（`video-recreation-ext-collab`）」唯一事实源，覆盖 P1-W1…P4B 与 fix 全部状态。
- `sop_autofix.py` 新增 `channel_routing` 自动区块（渲染至 `ROUTING_TABLE.md` 与 `video-recreation/SKILL.md`）；`sop_registry.load_channels()`；`sop_lint.py` 新增 C13「分流矩阵一致」（引用合法性、默认通道与 forbid 冲突、生图后端枚举、状态覆盖、主链正文写死 codex 默认通道告警）；新增 `tests/test_sop_channels.py`。
- 主链 P1/P2/P3/P4/fix、`master-controller-quota-routing.md`、全局 `codex-sol-commander` 与 `GEMINI.md` 统一改为双通道口径；P2/fix 持图双检：标准 Hydrogen High / 外协 Gemini 桌面端，GPT `api_vision` 仅点名备选。

---

## V4.9（2026-11-27）

- 正式发布 V4.9：新增 colab-video-translate 独立翻译扩展 Skill（挂入 P3→P4B，与 P4A 并行），将零 SSH Colab 控制面（colab-av）与 Demucs 人声/伴奏分离、去噪 ASR 及纯本地零 GPU 混音吸收进 colab-ssh-rclone、colab-voice-dubbing、P1/P4A 与 h3-chupian，并同步刷新 sop/registry.yaml 索引、文档自动区块与 release/antigravity-skills-v49/ 镜像。

---

## V4.8（2026-11-27）

- 接入 flow-music-bgm 扩展插件（after P3_DELIVERY_VERIFY / before P4B_MASTER_VERIFY / 可选并行 P4A），新增 sop_add_skill.py、sop_release.py、sop/ADD_SKILL.md、sop/CHANGELOG.md、sop/lint_baseline.json 与 git pre-commit 门禁；新建 release/antigravity-skills-v48/ 与 SHA256_MANIFEST.json（保留 v47 历史快照）

---

## V4.7（2026-11-27）— 按棒解耦与 SOP 可维护性改造基线

### SOP 工程化与可维护性底座（P1–P3）
- **单一事实源登记表**：建立 `sop/registry.yaml`（20 Skill、15 状态、4 阶段、触发词豁免）、`sop/models.yaml`（11 真实模型、7 角色、退役线与白名单）、`sop/facts.yaml`（11 核心常量与版本号）、`sop/deprecated.yaml`（7 禁用词）。
- **静态冲突检查器（`sop_lint.py`）**：落地 C01–C12 共 12 项检查（重名/双份副本、触发词撞车、产物重叠、输入断供、插槽非法/成环、模型引用、硬编码模型名、禁用词、状态枚举一致、断链/未登记、自动区块漂移、回退常量同步），新增 `--fix` 幂等自动刷新与 `lint_baseline.json` 历史警告基线过滤。
- **业务脚本解耦与自动回退**：`flow_plan_builder.py`、`v41_batch_guards.py`、`batch_ops.py` 接入 `sop_registry.py` 读表；手写默认值全部替换为 `sop_lint.py --fix` 自动生成的 `scripts/_sop_fallback.py`（写死 YAML SHA 校验）；`compute_phase_status` 支持 `extension_hints` 非侵入扩展槽。
- **文档自动区块**：`AGENTS.md`、`video-recreation/SKILL.md` 及 `video-recreation-p1..p4/SKILL.md` 接入 `<!-- SOP:BEGIN ... -->...<!-- SOP:END -->`，消除 `AGENTS.md` 6 个过时状态名（C09 清零）。

### 联合业务规范升级（归并自 `character-scene-style v2.7.0` 与 `video-prompt-writer v2.0.0`）
- **升级正式集九项交付**：在七项交付基础上正式纳入《`第NN集_台词生成表.xlsx`》（及 `.csv` 标准 9 列）与《`第NN集_剧本故事梗概与逐镜导演脚本.md`》，全集由第一棒窗 4 `verify-script-alignment` 与第三棒 `check-delivery` 九项硬门禁验收。
- **废除“占位符 + `fill-style`”初稿模式**：`第NN集_视频提示词.md` 初稿必须零占位符一步写死画风母词与人物造型，并经 `verify-script-alignment` 与 `当前主稿.md` SHA-256 强制对齐（`fill-style` 仅作跨集画风二次统一刷新备用）。
- **升级双轨原生音画直出**：Google Flow 双主力（`Omni Flash 1.2` 人物细节动作与中文普通话原生开口直出 + `Veo 3.1 Lite` 纯空镜与极简位移）官方 7 要素英文词 vs 即梦 `Seedance 2.0` 中文音画词；永久停用 `LatentSync` 等对口型模型，露脸开口镜标 `SKIP_FLOW_OMNI_NATIVE` / `SKIP_JIMENG_NATIVE` 跳过单句 TTS，Colab `IndexTTS-2.5` / `Fish Audio S2 Pro` / `VoxCPM 2` 仅合成心声 OS/画外音/旁白。
- **切分、分镜与 Flow 模型退役门禁升级**：`verify-cuts` 覆盖率硬门禁提升至 `>= 99.5%`；分镜头脚本统一标准 8 列（`A4:H4`）；`>= 2026-12-05` 硬阻断 `Veo 3.1 Quality` / `Veo 3.1 Fast` / `Omni Flash 1.1` 三款退役模型。
- **人物美型分级、两阶解锁与生图三选一**：全员落地 `_肖像.png` + `_主体.png` 双白底正面直视肖像；第二棒引入 `prototype-sheet --stage wave1/wave2`、`60` 次原子配额硬闸门及 `codex` / `local` / `flow` 生图三选一；统一即梦 Seedance 极简时序导戏模板；移除孤儿脚本 `split-video-10s.ps1`。

---

## 历史版本归档（归并自 `character-scene-style` & `video-prompt-writer` `version-history.md`）

### v1.4.0（2026-11-08）
联合版本：`character-scene-style`、`video-prompt-writer` 与 `dual-drama-workflow` 同步升级：
- **主代理（root）绝对零看图与三层用完即焚子代理闭环**：主代理严禁在自身上下文打开源帧、参考图、生成图或接触表；看图写词、极简指针并发生图（≤100 字参数）、【接触表+1K 原图双检】审图当场改词与一次补救全部由独立子代理 + `batch_ops.py` 闭环完成。
- **双端第一棒/第二棒分工与一键回填**：角色“原名→新名”改名权唯一归属第一棒（Antigravity）并锁定于 `角色改名与音色映射.json`；第一棒使用 `{{VISUAL_STYLE}}` 与 `【待填角色：...】` 占位符，第二棒通过 `batch_ops.py fill-style` 一键回填。

### v1.3.1（2026-11-07）
- 明确人物必须改名，并建立原名到新名的唯一映射；脚本、提示词、对白称呼、字幕、画内文字及人物/声线文件与索引同步使用新名；同一人物跨镜跨集保持一致，原名仅作内部追溯。

### v1.3.0（2026-11-07）
联合版本：`character-scene-style` 与 `video-prompt-writer` 同步更新（累计规则全量归档）：
- **分集与正片范围**：按原片时间轴每 6 分钟（360 秒）切分正式集，去除非剧情片头片尾但不移动源片 6 分钟切点。
- **长剧目录、编号与七项交付**：正式资产直属 `分集/第NN集/`；每集 `segment_01` 连续编号、段内 `镜头01` 编号；确立七项交付与全剧复用优先机制。
- **脚本、提示词与字幕**：延续内置 Excel 模板，增加多维自查；每 segment 最多 4 名说话角色、拆段不少于 4 秒；交付 UTF-8 BOM 三列字幕 CSV。
- **镜头、时间与帧图**：保留原片机位/朝向/空间关系；每镜首帧加片段尾帧命名与当前提示词绑定；缺帧按用途/内容/版本/路径核验。
- **人物、画风、生图与声线**：人物姓名/发色/服饰必改、全剧排查同脸；画风先实看参考反推绘画语言；说话与心声分音色跨集复用（2–3 秒参考音频）。

### v1.2.0（2026-10-30）
- 引入 Excel 分镜头脚本模板；确立切分视频 → 逐镜分析 → 生成 Excel 脚本 → 编写视频提示词流程，区分镜头与 segment 并保存源到生成时间映射。

### v1.1.0（2026-10-30）
- 建立版本标识，更新原片机位、合理运镜与转场、新增过渡加时、动作空间方向等视频提示词规则。
