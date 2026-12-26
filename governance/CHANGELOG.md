# Skill-as-Code 治理变更日志（CHANGELOG）

每次修改 L0 宪法、L1 策略/ADR、L2 契约/路由或增删 L3 Skill 时，必须在此追加记录，注明决策编号与回滚方式。

## [1.6.12]–[1.6.55]（gemini-web 分支合规同步说明）

- 独立代码树已同步最新 A 类客户端限流与热会话参数（`DAEMON_IDLE_TIMEOUT=1500s`、热页签空闲 `1800s`、`2h` 连续运行大休、三阶 403 熔断、`20/24h` 滚动冷启硬顶、1080p 超分 15s AAC 封装对齐容差），并过滤本机私有 `hooks.json`/`mcp_config.json` 与个人运营脚本；
- 同步新增解耦能力：`anime-b3-flow-video` + `tools/flow_video_adapter`（动漫 B3 Google Flow 枝干）、`tools/core/subtitle_contract.py`（字幕极致零标点硬门禁）、`voice-dubbing-studio` 解法 1/4（同镜连句/前缀续写/连贯门禁与反打藏口型标记）、视频复刻同镜星形锚点（Hop=1）+ 零成本 `reuse_prev_end` + `sha256` 接缝强检、`chief_steward` 本地常驻 Web 总控看板与只读 IMAP 邮件哨兵、Flow 一镜 60s 四维一致与极简三轮包、Flow 提示词卫生检测（色温/色号/向后引用），以及 `original-director-5gates.md`（原创/半原创导演 5 关挑刺规则）；
- 本分支锁定标准 Playwright 引擎，不含 B 类反机器逻辑与本机账号标识。

## [1.6.11] - 2026-12-10（gemini-web 分支同步说明）

- **宿主共享热守护解耦附着**：`flow_runner.py` 在默认 `--browser-engine auto` 下支持经本地 TCP 安全复用宿主已启动的合规共享热守护（仍严格核验 profile / PID / 端口 / 能力 / headed+ui_automation+chrome / 版本与边界；显式传 `--browser-engine playwright` 时保持强一致校验）；
- **视频 `S2S` 节拍底线保护**：新增 `TrafficPolicy.video_s2s_gap_sec = 210.0`（60m 恢复期 `240.0`）与 `--video-s2s-gap-sec`（`--min-gap-sec 0` 时自适应关闭，传 `0` 显式关闭），防止 3–4s 短镜把相邻提交间隔压缩至 3 分钟内。

## [1.6.10] - 2026-12-10

### 修复 Flow 上传工具栏兜底误点侧栏「创建集合/创建工具」导致的 `exit=23`
- **背景与根因**：
  - 已有媒体项目重进后，顶部真正上传按钮 `idx=0`（`aria="添加媒体菜单"`）短暂处于 `vis="hidden"`，而左侧栏 `idx=1`（`aria="创建集合"`）与 `idx=2`（`aria="创建工具"`）立即可见；原 `_find_visible_toolbar_add` 未过滤侧栏语义，直接误点「创建集合」并绕过顶栏唤醒复位逻辑，导致 8 秒找不到 `upload` 菜单项报 `exit=23`。
- **改动清单（零触碰已签发 ADR 决策锁，完全保持上下游接口兼容）**：
  - `.agents/skills/video-recreation/scripts/flow_traffic_guard.py`：`_find_visible_toolbar_add` 新增语义过滤（排除 `创建集合/创建工具/create collection/new collection/create tool`，优先匹配 `添加媒体/add media/upload`），补充目标区悬停唤醒、`wait_for(visible, 3000)` 等待及 `hid_by` 隐藏祖先诊断字段。
  - `.agents/skills/video-recreation/scripts/test_flow_image_automation.py`：补充 `6d` 回归单测并通过 `skillctl compile && skillctl check`。
- **回滚方式**：回退上述两文件并重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.6.9] - 2026-12-10

### 取消 Google Flow `600 积分/日` 本地锚定上限（默认无单日积分上限，同步三分支代码树与 `quota-cockpit`）
- **背景与根因**：
  - 经核查，Google Flow 官方并无“当日积分上限”（仅按月度/每日基础总积分余额扣费），此前脚本与文档中的 `max_daily_credits = 600.0`（`600 积分/日`）属于早期本地人为锚定，导致高时长视频波次在余额充足且未触及任何真实频控水位时被提前锁死。
- **改动清单（零触碰任何已签发 ADR 决策锁，完全保持上下游接口兼容）**：
  - `.agents/skills/video-recreation/scripts/flow_traffic_guard.py`、`flow_runner.py`、`flow_plan_builder.py` & `test_flow_plan_and_runner.py`：`TrafficPolicy.max_daily_credits` 与 `--max-daily-credits` 默认改为 `0.0`（`<= 0` 不设单日积分上限，仅显式传正数时启用可选预算保护）；看板在无上限时展示「24 小时已用积分 `X`（无单日上限）」；新增无上限放行与显式预算拦截单测。
  - `.agents/rules/flow-automation.md`、`.agents/skills/flow-video-runner/{SKILL.md,references/cli-and-troubleshooting.md}`、`release/code-trees/branch_docs.py`：移除 `600 积分/日` 说法并将其列入 V2 已废除旧规清单，重跑 `build_branch_trees.py` 同步 `agy` / `gpt` / `gemini-web` 三棵分支代码树。
  - `global:plugins/quota-cockpit`（`flow_quota/{constants,report}.py`、`lib/{settings,reports}.mjs`、`web/js/{app,render-flow}.js`、`PROJECT_INDEX.md` 及对应单测）：`DEFAULT_MAX_DAILY_CREDITS = 0.0`、`FLOW_POLICY_VERSION = 5` 自动迁移旧默认值 `600 -> 0`（保留用户非 `600` 自定义预算），`0` 时不拉高防风控水位/不误标红灯，UI 改为只读 24h 已消耗积分统计并支持设置框填 `0` 关闭上限。
- **回滚方式**：回退上述改动并重跑 `python -B release/code-trees/build_branch_trees.py && python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.6.8] - 2026-12-10（gemini-web 分支同步说明）

- 独立代码树同步 `1.6.5`–`1.6.7` 全量 A 类客户端节拍、视频上传纯等待、300s 签名 CDN 下载守卫与标准 Playwright 引擎锁定；
- 本地多账号隔离支持通过用户级 `~/.gemini/gflow_accounts_isolation.json` 持久化，确保本目录保持零敏感去敏态。

## [1.6.7] - 2026-12-09

### 动漫流水线 S3/S4/h3-chupian 按本段实际开口角色筛选 `voice_ref`（修复群像段误报音色超 3 段）
- **背景与根因**：
  - `anime-s3-storyboard-jimeng/scripts/storyboard_ops.py` 与 `anime-s4-jimeng-to-h3/scripts/make_h3_jobs.py`（及强依赖副本 `.agents/skills/h3-chupian/scripts/make_h3_jobs.py`）此前按全段 `cast`（所有同屏出场角色）收集 `voice_ref`，导致 4–5 人同屏但仅 1–3 人开口的段落（如《示例科普动画实验室》EP03 `S01/S02/S03/S08/S09/S10`）在 H3 静检与封包阶段误触发「音色引用超过 3 段」阻断，同时把未开口角色的参考音频冗余传入 H3 槽位。
- **代码改动（零触碰任何已签发 ADR 决策锁，完全保持上下游契约兼容）**：
  - `%USERPROFILE%\.gemini\config\skills\anime-s3-storyboard-jimeng\scripts\storyboard_ops.py`：新增 `speaking_cast_for_part(part, cast)` 并在 `validate_handoff` 按本段实际开口说话人筛选 `voice_refs`（仍严格校验 `≤ 3` 段）。
  - `%USERPROFILE%\.gemini\config\skills\anime-s4-jimeng-to-h3\scripts\make_h3_jobs.py` 与 `.agents/skills/h3-chupian/scripts/make_h3_jobs.py`：同步新增同源 `speaking_cast_for_part(part, cast)` 并在 `collect_refs` 中仅对本段实际开口角色生成 `<Audio M>`（沉默出场角色保留 `<Picture N>`，不占音色槽位；无 `lines` 且对白缺少显式说话人前缀的老格式兜底回退全员 `cast`）。
- **验证**：9 项边界断言（单人/多人/无台词/括号注记/简称唯一匹配/老格式兜底/无 `voice_ref` 开口者）与 EP01–EP04 48 段三方一致性回归全通过；`skillctl compile` / `check` / `adr check` 全绿。
- **回滚方式**：回退上述 3 个脚本的 `speaking_cast_for_part` 改动并重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.6.5]–[1.6.6] - 2026-12-09（gemini-web 分支合规同步说明）

- **视频上传客户端节拍与 `veo-lite` 分辨率防呆（`1.6.5` A 类特性同步）**：`install_gflow_client_pacing()` 同步覆盖生图 `upload_reference` 与视频 I2V/R2V `_upload_via_toolbar`（`3.5–7.5s` 纯等待 + `ContextVar` 防双等）；`TrafficPolicy` 新增视频本地上传动态缓冲 `video_upload_extra_gap_{base,per_file,cap}_sec`（默认 `15/8/45s`，0 上传站内 UUID 复用零额外等）；`flow_runner.py` 对 `veo-lite*` 携带 `--resolution 720p` 自动省略并告警；
- **生图签名 CDN 下载超时护栏与失败保留项目态（`1.6.6`）**：`install_gflow_client_pacing()` 在 `GenerationSurface.download_image` 作用域内将标准 Playwright `APIRequestContext.get` 超时提至 `300s` 并支持最多 1 次纯 CDN 超时重试（严格排除 WAF/4xx/5xx，0 提交额度）；`flow_session_worker.py` 与 `flow_image_runner.py` 在部分下载失败时持久化已建 `flow_project_id` 与已落盘图片；
- 本分支锁定标准 Playwright 引擎，不含 B 类浏览器反检测 / 行为模拟 / 验证探针逻辑，且已脱敏本机账号标识。

## [1.6.4] - 2026-12-09

### 接入右侧监控台 `quota-cockpit` 至全域代码树联动 + 对齐 Nano Banana 3（`nano3`）五日池
- **背景与痛点**：上游 Flow 升级至 `nano3`（`BELUGA_THINKING_MED` / `nano3_1k`）及 2K 放大升至 `460/500` 后，全局侧边栏插件 `quota-cockpit` 因未接入漫剧全域代码树，未在 `skillctl impact` / `skillctl check` 中触发联动提醒，导致三号账号的 `nano3_1k` 生图记录未被日池统计。
- **代码树治理与机械防漂移联动（零触碰任何已签发 ADR 决策锁）**：
  - `tools/skillgov/{loader,code_tree}.py`：放行 `global:plugins/` 规范路径解析，并在 `analyze_scoped_impact` Case 3（`skill`/`rule` 目标）自动汇总所属代码树节点与关联规则的显式动态边；
  - `governance/manju_tree.yaml`：新增第 29 个激活节点 `manju.executors.flow.cockpit`、新增 `scoped_params.flow.image.quota_pools` 跨仓同步契约、将 `.agents/rules/{flow-automation,flow-image-generation}.md` 与 `sop/models.yaml` 纳入 `manju.executors.flow.image` 指纹，并建立 `flow_traffic_guard.py` / Flow 规则 / `models.yaml` ↔ `global:plugins/quota-cockpit` 的双向显式动态边；
  - `tools/skillgov/tests/test_phase5_media_executors.py`：新增 `test_flow_guard_and_quota_cockpit_linkage_and_parity`，在 `skillctl check` 期间自动强校验 `flow_traffic_guard.py` 与 `quota-cockpit/flow_quota/constants.py` 的生图模型别名、`quota_pool` 映射及 Ultra 5 大本地安全日池上限零漂移。
- **右侧 `quota-cockpit` 同步对齐 `nano3`**：
  - 更新 `global:plugins/quota-cockpit/sidecars/cockpit/flow_quota/{constants,report}.py` 与 `web/js/render-flow.js`、`plugin.json`、`README.md`、`PROJECT_INDEX.md` 及测试套件：新增主力池 `nano3_1k`（Ultra `560/600`、Pro `140/150`、Free `18/20`，覆盖 `BELUGA_THINKING_MED`/`paper_volcano` 全别名）、将 `image_upscale_2k` 提至 Ultra/Pro `460/500`（Free `180/200`）、将 `nano_pro` 标为 Ultra 专属且 `2026-12-22` 退役（Pro/Free 标为不支持并保留 24h 历史已记数量展示）。
- **回滚方式**：回退本次代码树与 `quota-cockpit` 改动，重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.6.3] - 2026-12-09

### Google Flow 生图全面升级至 Nano Banana 3（`nano3`）与官方最新日池配额对齐
- **一手循证与背景（2026-12-09 Google Help `16729550`/`16352836` + 本机 `gflow-cli`）**：
  - Google Flow 于 2026-12-08 上线 **Nano Banana 3**（线协议 `BELUGA_THINKING_MED` / `paper_volcano`），原生 1K 官方 Ultra 日池 `600/日`（Plus/Pro `150`、免费 `20`）、原生 2K `300/日`（Plus/Pro `75`）、参考图硬上限提升至 `14` 张、网页端新增 Ultra `8K` 放大 `50/日`；
  - 图片 **2K 放大** Plus/Pro/Ultra 官方日池由 `200/日` 提至 **`500/日`**（免费仍 `200/日`）；图片 **4K 放大**仍为 Ultra 专属 `200/日`；
  - **Nano Banana Pro** 已收窄为仅 Ultra 可用（`500/日`）并将于 **`2026-12-22`** 正式退役；**Nano Banana 2.1 + 2 Lite** 官方仍维持 `1,000/日` 共享池（部分新账号已切至 NB3）。
- **本机与工作区全栈改动（零触碰任何已签发 ADR 决策锁）**：
  - **本机 `gflow-cli 0.114.0`（适配标准 Playwright 引擎）**：热修 9 个源码文件引入 `Model.BELUGA_THINKING_MED`（`nano3`/`nano-3`/`paper_volcano`）默认模型、修复 `_image_body_problem` 子串误匹配，并将 `ref_cap` 校正为官方/实测 `14`（原文件备份存于会话 scratch）；
  - **SOP 模型表、Rules 与 Skill 文档**：更新 `.agents/skills/video-recreation/sop/{models,deprecated}.yaml`（`image.character` 与 `image.normal` 主力统一切换为 `nano3`、`fallback: [nano2]`；登记 `nano3` `ref_cap: 14` / `quota_pool: nano3_1k`；为 `nano-pro` 标注 `sunset: "2026-12-22"`）；同步 `.agents/rules/{flow-image-generation,flow-automation}.md`、`.agents/skills/flow-image-runner/SKILL.md` 及 `.agents/skills/video-recreation-p2/references/stage-batch-gen-and-qc.md`，并经 `sop_lint.py --fix` 自动刷新 `video-recreation/SKILL.md`、`video-recreation-p2/SKILL.md` 与 `_sop_fallback.py`；
  - **流量守卫、生图调度器与 `ext_collab`**：升级 `flow_traffic_guard.py`、`flow_image_runner.py`、`flow_image_adapters.py`、`flow_image_qc.py`、`flow_session_worker.py`、`sop_registry.py` 及 `tools/ext_collab/{p2_desk.py,p2_ui.html,p2_flow_daemon_mgr.py}`——新增独立池 `nano3_1k`（本地 cap **`560/日`**）、2K 放大本地 cap 提至 **`460/日`**（4K 保持 `100/日`、2.1 备池保持 `960/日`、Pro 保持 `480/日`），默认生图切至 `nano3`，`--fallback-policy auto` 下 `hero` 严守 `nano3`、`normal` 满池自动降级 `nano2`；修复 `p2_desk.py` 将 `flow_fallback_policy` 透传给 `plan` 时的参数映射；
  - **全量验证全绿**：`test_flow_image_automation.py`（87/87 OK）、`video-recreation/tests`（44/44 OK）、`tools/ext_collab/tests`（变更模块 23/23 & 全量 275/275 OK）、`flow_session_worker.py --self-test`（OK）、`skillctl compile && skillctl check && skillctl adr check`（0 errors, 0 warnings, PASS）。
- **回滚方式**：回退本次 Git 提交并重跑 `python -B .agents/skills/video-recreation/scripts/sop_lint.py --fix && python -B tools/skillctl.py compile && python -B tools/skillctl.py check`；本机 `gflow-cli` 可从备份目录还原 9 个 `.py` 文件。

## [1.6.2] - 2026-12-09

### 历史复刻双流派（`9:16` + `16:9`）P1 静态首尾帧提示词全面升级为 AGY 子代理全量看原帧精写
- **设计动机（防省小额造成 P2 更大返工损耗）**：
  - `16:9 → 9:16` 零裁切上下扩画需 3.16× 高度（68.4% 面积靠 AI 脑补），Python 不看原帧盲拼场级模板易引发室内误扩天空、高清平静肖像卡压过暗糊原帧动作势能（`SEMANTIC_MISMATCH`）与多人同脸；即使 `16:9 → 16:9` 同画幅也由 AGY 子代理直看 1080p 原帧 PNG 写镜级提示词，不再裸依赖原图与泛模板。
  - 官方 Gemini API（`ADR-0007`）零改动、零增量费用，仍专责原生动态视频（L1/L2/L3 与 L4-2）；与下游 P2 GPT 静态审图重新形成跨厂商异源盲审闭环。
- **代码与模板改动（零触碰任何已签发 ADR 决策锁）**：
  - `tools/ext_collab/historical_9x16_v2.py` & `tools/ext_collab/historical_9x16.py`：
    - 将 `hist-run` / `generate_static_frame_prompts` 默认参数升级为 `--frame-prompts all_vision --frame-prompts-channel agy`（显式兼容保留 `hybrid` 与 `codex_sol_bridge` / `api_vision` 备选）；
    - 新增 `export_agy_frame_prompt_packs`（按场次分批且严格 `≤ 6` 张 1080p 原帧/批，自动透传 L3 `narrative_intent_zh` 与 `video_prompt_en`）与 `ingest_agy_frame_prompts` / `ext_bridge.py hist-ingest-frame-prompts --strict`（校验非空字段、`chain_from_prev` 复用前缀与零 `.png`/`.jpg` 文件名泄漏，原子回填 `frame_prompts_cache/`、`shots_l3.json` 与 `production_sheet.csv`）；
    - 修复 `_assemble_shot_prompts` 对 `REUSE_PREV_FINAL_LAST_FRAME:` 链式复用首帧原样保留，不再误拼前置画风锚点。
  - `tools/ext_collab/templates/historical_{9x16,16x9}_prompts.md`：保持 11 节契约一致、零改动 `SYSTEM_INSTRUCTION`（保 95% 星形缓存），同步升级 `STATIC_FRAME_PROMPT_CODEX` 写词铁律（接入 `narrative_intent_zh` / `video_prompt_en`、左右人物站位映射与镜级扩画/动作势能锁定）。
  - `.agents/skills/video-recreation-ext-collab/{SKILL.md,references/profile-16x9-to-9x16-p1.md,references/profile-16x9-to-16x9.md}`：同步表 A 与双流派 P1 文档。
  - `tools/ext_collab/tests/test_historical_9x16.py`：新增 `test_agy_default_all_vision_pack_ingest_and_fail_closed_gates`，覆盖 `9:16` 与 `16:9` 全量导出、≤6 图分批、`narrative_intent_zh` 透传、fail-closed 拦截、回填与 `--resume` 命中缓存。
- **回滚方式**：回退本次提交并重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check --strict-adr`。

## [1.6.1] - 2026-12-09

### 0agy 二代旧流与弃用通道归档瘦身（保留一代打包）+ 代码树优化
- **抽离共享运行核心与活跃体检（零破坏现网主链与 P2 Autopilot / 交付台）**：
  - 新增 `tools/ext_collab/runtime_core.py`，承接 `AutopilotStop` / `_check_workspace` / `_checkpoint` / `run_command` / `GEMINI_RELAY_DEPRECATED` 及 3 个活跃通道体检命令（`doctor-openai` / `doctor-secondary` / `doctor-api`）；
  - 解耦 `ext_bridge.py`、`ext_desk.py`、`multi_episode.py`、`worker_dispatch.py`：`ext_bridge.py` 彻底移除 `autopilot` / `autopilot-repair` / `chrome-login` / `doctor-chrome` / `chrome-close` / `doctor-gemini-relay`；`worker_dispatch.py` 移除已弃用的 `dispatch_gemini_relay`；`ext_desk.py` 保留全部 `P2 Desk` / `P2 Autopilot` / `build-w4` / `Board` 宿主功能，对已归档的 `advance` / `start_repair` 与 `chrome_gemini` / `gemini_relay` 执行 fail-closed（`410 LEGACY_ARCHIVED` / `400 DEPRECATED`），并默认 `no_auto_advance=True`。
- **二代旧自动流与弃用模块完整归档（保留 Git 历史与一代手工打包）**：
  - 保留全部一代手工打包（`p1_pack.py` / `p1_ops.py` / `p1_w4.py` / `p1_lint.py` / `p1_sources.py`）、三代历史双流派 V2（`historical_9x16*` / `historical_profiles.py` / `video_eye.py` / `ab_split_qc.py`）与 `P2 Autopilot` / 交付台；
  - 将二代旧自动流（`ext_autopilot.py`、`p1_candidate.py`、`p1_repair.py`）、二代 Chrome 自动化（`adapters/chrome_cdp_adapter.py`、`adapters/selectors.yaml`）、已弃用中转（`adapters/gemini_relay_adapter.py`、`tools/gemini_relay_guard/`）及 8 个纯二代历史测试整洁归档至 `tools/ext_collab/_archive_legacy/` 与 `tools/_archive_legacy/`（附 `README.md` 索引说明）；
  - 保留并剪枝 7 个混合测试文件，新增 `tools/ext_collab/tests/test_legacy_archive_and_runtime_core.py`（5 项归档与解耦回归），全量 `tools/ext_collab/tests` 达成 **274 passed (0 failed)**。
- **代码树与文档优化（零触碰任何已签发 ADR 决策锁）**：
  - 优化 `governance/manju_tree.yaml`：将 `_archive_legacy` 加入 `ignore_dirs`；将 `01_remake_0agy` 板块与域标题校正为「`01_remake_0agy 0agy 外协工具链（跨 P1/P2/P4）`」（保留 `"漫剧前期"` 召回别名）；同步更新 `manju.0agy.{p1_prep,p2_prep,vision_qc,board_ui}` 入口与单测并重编 `governance/.compiled/{code_tree,skill_headers}.json`（**28/28 `active`，0 告警**）；
  - 同步 `.agents/skills/video-recreation-ext-collab/SKILL.md` 表 B 速查口径，清除旧 `ext_autopilot` / `autopilot` 过时指引。
- **回滚方式**：回退本次提交并重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check --strict-adr`。

## [1.6.0] - 2026-12-08

### Phase 5c：漫剧 0agy 双流派完备（`16:9→9:16` + `16:9→16:9`）、V2/P2 Autopilot 全面接入与代码树全 28 节点激活
- **双流派规格与横屏 `16:9→16:9` 完整落地（零触碰 `ADR-0004`/`0006`/`0007`/`0008` 受锁文件）**：
  - 新增 `tools/ext_collab/historical_profiles.py`（`historical_9x16` / `historical_16x9` 规格单一事实源、冲突校验、`DEFAULT_VIDEO_FPS = 24.0` 帧率锁定与 `AspectContract` 衔接）与 `tools/ext_collab/templates/historical_16x9_prompts.md`（11 段全量契约、`S_same_aspect_1to1` 同画幅 1:1 构图、24fps、防贴纸打光、`narrative_meaning_fidelity` 与 `SEMANTIC_MISMATCH` 一票否决）；
  - 改造 `tools/ext_collab/historical_9x16.py`、`tools/ext_collab/historical_9x16_v2.py` 与 `tools/ext_collab/ab_split_qc.py`：`hist-cut`/`hist-run`/`hist-patch`/`hist-ab-split`/`hist-ab-preview`/`hist-qc-*` 全链路支持 `--profile {historical_9x16,historical_16x9}`；补齐 `STATIC_KEYFRAME_QC_SCHEMA.scores.narrative_meaning_fidelity` 缺失键；AB 分屏新增 `--layout {hstack,vstack}` 与 24fps 预览卷默认帧率；
  - 打通 P2 全自动链路（`p2_pack_ingest.py`、`p2_autopilot.py`、`adapters/codex_sol_adapter.py`、`p2_desk.py`）：接入自动解析并校验 `remake_profile` 与 `aspect_ratio`（冲突硬拦 `CONFLICTING_ASPECT_RATIO`），在 Autopilot 状态中与 Flow 账号 `flow_profile` 严格隔离，向下游 `flow_image_runner.py` 与 `CodexSolQcAdapter` / `OpenAiQcAdapter` 自动透传画幅与流派质检规则。
- **0agy 文档同步与漫剧代码树 28/28 全激活**：
  - 同步 `.agents/skills/video-recreation-ext-collab/{SKILL.md,references/profile-16x9-to-9x16-{p1,p2,p4}.md}` 与 V2 / `ADR-0007`（禁 `low` 档，2.5 FPS `high` 整集根）/ `ADR-0008` / `P2 Autopilot` 对齐；将 `references/profile-16x9-to-16x9.md` 从 `PENDING` 占位升级为完整 P1/P2/P4 规范并新增 3 个唯一语义锚点（`profile_16x9_{p1,p2,p4}`）；
  - 更新 `governance/manju_tree.yaml`：将 `manju.0agy.profile_16x9_to_16x9` 升为 `active`，补齐 `historical_9x16_v2.py`、`p2_autopilot*`、MCP/Guard 入口与全部单测登记，全树达成 **`active=28 / legacy_mapped=0 / placeholder=0`**（0 告警）；
  - 新增 `tools/ext_collab/tests/test_historical_16x9_profile.py` 并升级 `tools/skillgov/tests/test_phase5_media_executors.py`（31 锚点唯一校验 + 16:9 零串台召回），全套离线单测 + `skillctl compile` + `skillctl check --strict-adr` 全绿。
- **回滚方式**：回退本次提交并重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check --strict-adr`。

## [1.5.2]–[1.5.10] - 2026-12-07..08（gemini-web 分支合规裁剪说明）

- 本分支仅保留客户端 WAF/403 节拍等待、单飞锁、跨模态冷却、Windows Job Object `daemon start` 前置防误启检测、`exit=32` 失效 UUID 避障与标准标签页回收；
- B 类浏览器反检测 / 行为模拟 / 验证探针逻辑不在本分支包含范围内。

## [1.5.1] - 2026-12-07

### 安全加固与契约修复（GPT-6.2-Sol 全链路灰测 · 第一批 P0/P1 修复，Carbon 执行）
- **LibTV 计费安全与并发隔离（P0-01 + P0-02 + P1-06）**：
  - `tools/libtv_mcp/request_resolver.py` & `tools/libtv_mcp/libtv_client.py` & `.agents/skills/libtv-video-runner/{SKILL.md,scripts/libtv_runner.py}`：
    - 将 `stage_only` 与输出路径隔离 `resolve_isolated_out_file` 统一移入同一 `submit_lock` 临界区并前置对账；状态机 `_scan_composite_state()` 严禁非付费 `staged` 遮蔽未决付费态（`pre_submit`/`submitted`/`submitted_unknown`）；
    - 新增 `infer_ledger_root_from_out_file` / `resolve_default_ledger_path` / `resolve_ledger_lock_path`，统一 CLI 与 MCP 默认 WAL 账本为 `.libtv_submission_ledger.jsonl` 与同一锁路径，同时平滑兼容双读历史 `.libtv_runner_ledger.jsonl`；
    - `download_node()` 改为独立 `.libtv_dl.part.<pid>.<uuid>` 暂存目录校验后原子 `os.replace` 发布。
  - `tools/libtv_mcp/tests/test_libtv_request_and_billing.py`：新增 `test_07`（`submitted_unknown -> stage_only -> live` 零重扣）、`test_08`（CLI `cmd_batch` 与 MCP 省略 `ledger` 共用账本与锁）、`test_09`（并发异画幅同路径隔离与原子下载）。
- **画幅正则边界修复**：
  - `tools/core/aspect_contract.py`：`_RATIO_PAIR_RE` 增加 `(?<!\d)...(?!\d)` 数字边界，拦截 `"1016:9"` / `"16:9000"` 等粘连误匹配，并在 `tools/core/tests/test_aspect_contract.py` 补反例回归。
- **切片硬门禁加固（P1-05）**：
  - `.agents/skills/video-recreation/scripts/cloud_pipeline.py`：`_load_batch_ops_module()` 执行前预注册并异常回滚 `sys.modules`；`cmd_slice()` 将 `verify_cuts_csv` 门禁前移至建目录前，模块/函数缺失时明确报 `VERIFY_CUTS_GATE_UNAVAILABLE` 并 `exit(2)`，严禁静默放行。
- **P4 已封板母版规格统一消费（P1-07）**：
  - `.agents/skills/video-recreation/scripts/{v42_fcpxml_and_master_qc,v41_cloud_engines,v47_proxy_fcpxml}.py`：正常生成/验片/封板/代理时间线入口统一切入 `resolve_locked_master_spec_v46()`；已通过终检报告含 `target_fps` 时稳定锁定该帧率（如 `60fps`），未封板旧 `60fps` 计划仍保留 `LEGACY_PLAN_FPS_CONFLICT` 锁 `24fps`；在 `.agents/skills/video-recreation/tests/test_phase4_aspect_and_guards.py` 新增两项离线回归单测。
- 回滚方式：在工作区 `<WORKSPACE_ROOT>` 对本批原子提交执行 `git revert <commit>` 后重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check --strict-adr`。

## [1.5.0] - 2026-12-06

### 新增与激活（漫剧流程代码树 V2.1 · Phase 5：`04_media_executors` 干净节点激活与闭环）
- **严守 `ADR-0004` 零触碰与平行窗口 Flow WIP 避让原则（按用户确认方案 B + 方案 1a）**：
  - 零修改受 `ADR-0004` 锁定的 `.agents/skills/colab-voice-dubbing/SKILL.md` 与 `.agents/skills/colab-ssh-rclone/SKILL.md`；
  - 零触碰/零暂存平行窗口未提交的 `.agents/skills/flow-image-runner/SKILL.md` 及 10 个 Flow 脏 WIP 文件，`manju.executors.flow.image` 暂保持 `legacy_mapped`（标注 `Phase 5b` 待并行窗 WIP 提交后再补锚点激活）；`manju.0agy.profile_16x9_to_16x9` 按原计划保持 `placeholder`。
- **补齐 19 个标准语义锚点与显式动态边（6 份干净未锁定文档）**：
  - `flow-video-runner`（9 个锚点：`SKILL.md` `redlines`/`project_setup`/`plan_and_dry_run`/`wave_run`/`upscale_1080p`/`exit_codes`/`handoff_p4a` + `references/cli-and-troubleshooting.md` `cli_params`/`troubleshooting`），登记 `flow_runner.py -> flow_video_worker.py`（`subprocess_daemon_worker`）动态边并绑定 `governance/contracts/video-recreation.yaml#p3_to_p4`；
  - `flow-music-bgm`（5 个锚点：`SKILL.md` `redlines`/`fmusic_cli`/`serial_generate`/`bgm_manifest` + `references/prompt_templates.md` `davinci_mix_ref`），同步挂载 `prompt_templates.md` 与 `index.yaml` 入口；
  - `colab-video-translate`（3 个锚点：`SKILL.md` `redlines`/`translate_pipeline`/`zero_ssh_infra`）与 `colab-voice-dubbing`（2 个锚点：未锁定 `references/colab-notebook-cells.md` `notebook_cells`/`troubleshooting`），登记 `colab-notebook-cells.md -> resources/colab_h200_voice_dubbing.ipynb`（`notebook_template_ref`）动态边；`colab-ssh-rclone` 保持经 `skills`/`entries` 入树召回。
- **代码树节点激活与离线契约单测**：
  - 在 `governance/manju_tree.yaml` 将 `manju.executors.flow.video`、`manju.executors.flow.bgm`、`manju.executors.colab.audio` 全部 3 个干净节点由 `legacy_mapped` 升级为 `status: active`（全树 28 节点：**`active=26 / legacy_mapped=1 / placeholder=1`**，0 告警）；
  - 新增 100% 离线单测 `tools/skillgov/tests/test_phase5_media_executors.py`（5 项测试：全树状态分布、19 锚点唯一性与非空正文校验、动态边解析、`ADR-0004` 红线与 Notebook JSON 完整性、以及 `skillctl context` 三域召回，零污染生产编译产物）。
- 回滚方式：在工作区 `<WORKSPACE_ROOT>` 对 Phase 5 原子提交执行 `git revert <commit>` 后重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.4.0] - 2026-12-06

### 新增与激活（漫剧流程代码树 V2.1 · Phase 4：`02_remake_main` 主链解耦与激活）
- **三层画幅契约落地主链（零触碰 `ADR-0001`..`ADR-0004` 受锁文件与 `SOP:BEGIN/END` 生成区块）**：
  - `.agents/skills/video-recreation/scripts/batch_ops.py` 接入 `tools/core/aspect_contract.py` Layer 1 `ProjectPreference`（支持外部 `cwd`/独立发行目录安全回退），新增 `resolve_project_aspect_preference`（`strict_two` 标准化、全角冒号兼容、未配置返回 `None`、冲突告警与 `source_chain`），`resolve_project_aspect_ratio` / `normalize_aspect_ratio` 保持 100% 向后兼容；同步清理 0 引用的死函数 `_legacy_verify_cuts_csv_unused`；
  - `.agents/skills/video-recreation/scripts/v42_fcpxml_and_master_qc.py` 严格接入 Layer 3 `LockedMasterSpec`，新增 `resolve_locked_master_spec_v46` 将已封板/既有 P4 任务清单（`第四棒成片母带终检.json`[仅限已通过/已封板]、`phase4_tasks.json`、`Colab_A100_超分任务清单.json`）与新任务项目偏好（`style_and_cast.json`、`分集索引.json`）物理隔离，绝不串改旧项目并输出 `LOCKED_MASTER_ISOLATED` / `LOCKED_MASTER_EXPLICIT_OVERRIDE` 告警；`resolve_aspect_ratio_v46` / `resolve_p4_profile_v46` 保持 100% 向后兼容；
- **前置护栏、冗余清理与离线单测加固**：
  - 升级 `.agents/skills/video-recreation/scripts/sop_lint.py` C09 状态机扫描器，支持 AST 解析 `scripts/` 下拆分状态机模块及 `registry.yaml` 可选 `state_machine_sources`，不再写死仅扫两个函数体；
  - 清理 `.agents/skills/video-recreation/references/` 下 4 份全仓零引用的历史迁移存根（`phase1-script-and-prompts-sop.md`、`phase2-batch-image-sop.md`、`phase3-video-audio-davinci-delivery.md`、`targeted-image-fix-sop.md`），保留 2 份仍有归档/基线引用的存根；
  - 新增 `.agents/skills/video-recreation/tests/test_phase4_aspect_and_guards.py`（10 项离线单测），覆盖 `batch_ops` `ProjectPreference`、`v42` `LockedMasterSpec` 物理隔离与外部 `cwd` 加载、`cloud_pipeline.py` 动态加载 `batch_ops.py` 及 `verify_cuts_csv` 硬拦截、以及 `sop_lint` C09 拆分模块追踪；
- **代码树节点激活与标准语义锚点**：
  - 为 `02_remake_main` 关联的全部 11 个 Skill（22 份文档：工作区 21 份 + 全局仓 `video-recreation-entry/SKILL.md` 1 份）补齐 33 个标准语义锚点；
  - 在 `governance/manju_tree.yaml` 将 `manju.remake.{router,p1,p2,p3,p4,fix,references}` 全部 7 个节点由 `legacy_mapped` 升级为 `status: active`，更新 `scoped_params.project.aspect_ratio` 追踪符号、锚点与单测（全树 28 节点：`active=23 / legacy_mapped=4 / placeholder=1`，0 告警）。
- 回滚方式：可分别在全局仓库 `%USERPROFILE%\.gemini\config` 与工作区 `<WORKSPACE_ROOT>` 对 Phase 4 原子提交执行 `git revert <commit>` 后重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.3.0] - 2026-12-06

### 新增与激活（漫剧流程代码树 V2.1 · Phase 3：`03_kids_anime` 双仓协同）
- **`audit_and_sync.py` 单一事实源去重（零触碰 `ADR-0002` / `ADR-0004` 受锁文件）**：
  - 在全局仓库新建共享单源模块 `global:tools/_manju_anime_core/{__init__.py,audit_and_sync.py}`（支持 `main(argv=None)` 便于离线测试，保持 100% 原始 CLI 与规则兼容）；
  - 将 `global:skills/kids-science-script/scripts/audit_and_sync.py` 与 `global:skills/anime-s1-script/scripts/audit_and_sync.py` 改为薄入口转发包装器（均透明转发 CLI 与模块导出符号），彻底消除跨 Skill `duplicate_pair` 漂移风险；
- **S5→S6 交接契约、动态边解耦与 `ADR-0004` 红线验证**：
  - `.agents/skills/h3-chupian/scripts/run_colab_cli.ps1` 解耦旧版 `ai-anime-series` 强依赖，优先调用现役 `global:skills/anime-s6-colab-video/scripts/review_clip.py`（缺失时保留兜底兼容）；
  - 新增 `global:tools/_manju_anime_core/test_audit_and_sync.py`（5 项）与 `test_s5_s6_handoff.py`（3 项）共 8 项 100% 离线单测，覆盖双薄包装器转发与 CLI `sync/audit` 回归、`upload_to_gdrive.py --check-receipt` 与 `pipeline_status.py` 的 S1→S6 推进/篡改过期检测，以及全部 Colab PowerShell 调度器 `try/finally` + `/tmp/rclone.conf` 清理 + `colab stop` 释卡静态红线；
- **代码树节点激活与标准语义锚点**：
  - 为 `03_kids_anime` 关联的 10 个现役 Skill（11 份文档：全局 10 份 + 工作区 `.agents/skills/h3-chupian/SKILL.md`）补齐 23 个标准语义锚点；
  - 在 `governance/manju_tree.yaml` 将 `manju.kids_anime.{router,s1_script,s2_s3,s4_to_h3,s5_upload,s6_colab_h3}` 全部 6 个节点由 `legacy_mapped` 升级为 `status: active`，绑定精确 `doc_anchors`、离线 `tests` 及最新 `thin_wrapper_forward` / `subprocess_cli` / `remote_upload_ps1` / `notebook_embed` 动态边（全树 28 节点：`active=16 / legacy_mapped=11 / placeholder=1`）。
- 回滚方式：可分别在全局仓库 `%USERPROFILE%\.gemini\config` 与工作区 `<WORKSPACE_ROOT>` 对 Phase 3 原子提交执行 `git revert <commit>` 后重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.2.0] - 2026-12-06

### 新增与激活（漫剧流程代码树 V2.1 · Phase 2：`01_remake_0agy`）
- **0agy 画幅契约接入与动态化（零触碰 `ADR-0001` / `ADR-0003` 受锁文件）**：
  - `tools/ext_collab/common.py` 接入 `tools/core/aspect_contract.py`（`ProjectPreference` / `EffectiveRequest` / `normalize_aspect_ratio` / `ratio_to_float`），新增 `resolve_project_aspect_preference` 与 `resolve_effective_aspect_request`（支持 `explicit_aspect > profile > global_registry > episode_director_bible > style_and_cast > core fallback > default`），`resolve_project_aspect_ratio` 与 `resolve_explicit_project_aspect_ratio` 保持 100% 向后兼容；
  - `tools/ext_collab/ab_split_qc.py` 将 AB 分屏标签（`orig_aspect_label` / `gen_aspect_label`）与 L4-0 本地硬检（`expected_aspect_ratio` / `inferred_aspect_ratio`）接入 `AspectContract` 动态驱动并补充 `--orig-aspect` / `--expected-aspect` 可选 CLI 参数，默认保持 `historical_9x16`（`16:9` 原片 + `9:16` 新片）100% 行为不变；
- **代码树节点激活与标准语义锚点**：
  - 为 `.agents/skills/video-recreation-ext-collab/SKILL.md` 及 `references/profile-16x9-to-9x16-p{1,2,4}.md` 补齐 7 个标准语义锚点（`redlines` / `board_ui` / `p1_prep` / `video_eye` / `p2_desk` / `p2_qc` / `vision_qc`）；
  - 在 `governance/manju_tree.yaml` 将 `manju.0agy.{p1_prep,p2_prep,vision_qc,board_ui}` 从 `legacy_mapped` 升级为 `status: active` 并绑定精确 `doc_anchors`（保留 `manju.0agy.profile_16x9_to_16x9` 为 `placeholder`），同步更新 `scoped_params.project.aspect_ratio` 追踪符号与测试覆盖；
- **仓库卫生与离线单测加固**：
  - 将 `tools/hooks/.state/` 加入 `.gitignore` 并从 Git 索引移除跟踪残留；
  - 在 `tools/ext_collab/tests/test_aspect_ratio_and_gates.py` 与 `test_ab_split_qc.py` 补全 `AspectContract` 优先级/冲突告警/profile 覆写与动态 L4-0 画幅硬检离线回归单测。
- 回滚方式：可按 Phase 2 原子提交执行 `git revert <commit>` 后重跑 `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`。

## [1.1.0] - 2026-12-06

### 新增与加固（漫剧流程代码树 V2.1 · Phase 0 + Phase 1）
- **Phase 0（双仓隔离、严格 ADR 门禁与 Hook 路径加固）**：
  - 全链路贯通 `AGY_WORKSPACE_ROOT` / `AGY_GLOBAL_CONFIG_ROOT` 隔离变量（`tools/skill_index.py`、`tools/skillgov/{loader,graph,compiler,linter,scaffold}.py`、`tools/skillctl.py`、`global:tools/sop_route.py`、`global:hooks/step_and_role_gate.py`），隔离根零回退生产根；
  - 加固 `skillctl check --strict-adr`（`scaffold.py`）：默认对比 `HEAD` + 未追踪文件防暂存漏检、合并 `HEAD` 与盘面锁表防删改/降级 `ADR-*.yaml`、仅独立 `status: accepted` 且显式 `supersedes` 的新 ADR 可放行；
  - 加固全局 Hook `step_and_role_gate.py`：新增 `_resolve_target_path` 堵死 Gate E/D 相对路径与 `./`/`../` 绕过；普通模式 `EXEC_TOOLS` 纳管 `skillctl read/context` 与 `skill_index read` 受管步骤卡拦截；`SkillGraph.impact()` 默认 `record_receipt=False` 避免单测污染生产回执。
- **Phase 1（`manju` 全域代码树 + 分页闭包 + `AspectContract` + LibTV 计费安全垂直切片）**：
  - 新增薄结构索引 `governance/manju_tree.yaml`（6 大板块、28 节点：`active=6`、`legacy_mapped=21`、`placeholder=1`，零悬空路径）与 AST/分页闭包引擎 `tools/skillgov/code_tree.py`，新增 `skillctl tree`、`skillctl context`（先锁域防串台、裸动作歧义拦截、12KB 双遍完整分页零截断、运行态 `GLOBAL_ROOT_MISSING` / `STALE_FINGERPRINT` / `UNRESOLVED_DYNAMIC_EDGES` 显式告警）及升级版 `skillctl impact`（支持 `libtv.settings.ratio`、`project.aspect_ratio`、`file:Class.method`）；
  - 新增纯标准库最小画幅契约 `tools/core/aspect_contract.py`（三层语义分离 `ProjectPreference` / `EffectiveRequest` / `LockedMasterSpec`，兼容 `auto`/`adaptive`）及单测 `tools/core/tests/test_aspect_contract.py`（5/5 OK）；
  - 落地 LibTV CLI/MCP 100% 同构与防双扣切片（`tools/libtv_mcp/{request_resolver,libtv_client,schema_engine,server,v47_adapter,cli_transport}.py`、`.agents/skills/libtv-video-runner/{SKILL.md,scripts/libtv_runner.py}`）：五级画幅优先级与冲突告警、`activeWhen`/模型原生默认画幅兼容与 Fail-Fast、后置 Schema 归一化复合键 `(segment_id, request_fingerprint)` 隔离、账本级 `SingleFlightLock` 防 TOCTOU 双扣、付费前 `pre_submit` WAL + 远端 `get_node` 四分支对账、`stage_only -> live` 节点复用、离线 `dry_run` 零 transport 调用、以及严格校验真实视频宽高的 `--resume-legacy`；
  - 补齐离线单测集 `tools/libtv_mcp/tests/test_libtv_request_and_billing.py`（6/6 OK）、升级 `tools/skillgov/tests/test_skillgov.py`（7/7 OK，零生产污染断言）与 `global:hooks/test_hooks.py`（12/12 OK），经 `gemini-4-carbon-high` 两轮独立只读审查由 `REJECT` 转 **`PASS`**。
- 回滚方式：未执行自动提交，工作区基线 `df02a2fa`、全局配置基线 `a774e49b`，未触碰工作区任何存量 WIP 文件。

## [1.0.3] - 2026-12-06

### 变更
- 实施 Flow 生图 V2.1 零额外降速 5 项实测精准修复及四轮独立红队审查闭环加固（增量叠加 `1.0.2`，保持 `6 次/波`、`4–6m`、`24/h`、S2S `60–80s` + F2S `15–22s`、`daily_heat_rest_every=0`、`DAEMON_IDLE_TIMEOUT=1500s` 及前台 `daemon serve` 高效默认不变），涉及 `.agents/skills/video-recreation/scripts/flow_image_adapters.py`、`flow_traffic_guard.py`、`flow_runner.py`、`flow_image_runner.py`、`flow_image_qc.py`、`flow_session_worker.py`、`flow_video_worker.py`、`test_flow_image_automation.py`、`test_flow_plan_and_runner.py` 与 `.agents/rules/flow-automation.md`、`flow-image-generation.md`、`.agents/skills/flow-image-runner/SKILL.md`：
  1. **防错误二次上传（角色档案去冗余本地 `--ref` + 持久化 `sources` 重算 + 同项目只读 `gflow.db` SHA-256 站内 UUID 复用）**：`extract_character_registry` 保留 `role_key`/`display_name` 且幂等防双重标准化丢字段；`normalize_entity_names` 保留中间空显示名占位防止位置错配；`extract_prompt_mentions` 对齐 `gflow_cli/services/mentions.py` 词边界与 `@@` 转义规则；`dedupe_character_local_refs` 扫描全祖先目录识别非肖像素材、对同名多实体跳过自动删除记 `ambiguous_character_names`，并在 `deduped_character_refs` 同步记录被删肖像当时实测 `sha256`；`cmd_plan` 持久化规范化 `plan["sources"]`（`character_registry` / `reuse_project_media_map` / `gflow_db` / `no_gflow_db_reuse` / `explicit_profile` / `profile`），`cmd_run` 自动继承显式来源并按 `cli_profile > plan.sources.explicit_profile > 当前默认 profile` 顺序解析有效 `profile`（显式来源缺失或损坏返回 `EXIT_VALIDATION_ERROR`）；运行期始终从 `canonical_refs` 重算并执行提交前终检（跨项目未重绑显式实体替代肖像严格以登记 SHA-256 优先核验，禁止凭原路径或文件名启发式绕过哈希不一致阻断），图片与视频真实生成前必须确定非空会话账号，未解析到时返回 `EXIT_VALIDATION_ERROR`。视频只检查本轮待跑片段，拒绝 CLI 与片段账号冲突或多个显式账号混排。账本、单飞锁、daemon state、worker 和归档使用同一账号。真实 worker 的成功回执缺少 `profile`、值为空或错配时，进入 `IN_FLIGHT_UNCERTAIN` 待对账；`load_gflow_db_project_media_map` 按 `assets.created_at DESC, lf.created_at DESC, a.id DESC` 排序、严格匹配有效 SDK profile、跳过无有效 64 位十六进制 SHA-256 的行并支持 `#/%/?` 与 Windows UNC 只读 URI；运行态 `state`/`extra_map` 严格要求 `status=="DONE"` + 条目级 `project_id` + 精确 `profile`，缺失 `ret_pid` 拦截待对账；Same Image 门禁合并 worker 回传的 `input_media_ids`（覆盖 SDK `@Name` 解析注入的媒体 UUID），主动反查运行态与 `gflow.db` 且仅对磁盘 SHA-256 仍一致的本地副本做视觉比对（过期副本记 `stale_local_copy_sha256_mismatch`）；
  2. **`i2i`/视频真上传双令牌纳入 10m 合并滑动窗与诚实上传回执/待对账语义**：`TrafficGovernor._summarize_recaptcha_window` 明确显式 `submit_tokens` 优先于旧 `recaptcha_tokens` 且执行严格 `> cutoff` 边界，`waf_window_tokens = submit_tokens + upload_tokens`（保留正向等待精度 `>= 0.001s`、`character` 豁免 10m 窗阻断）；提交前 `check_pre_submit` 与 `check_image_pre_submit` 新增 `fallback_uploads` 参数，对含已验证本地回退副本（允许触发 `frame_ref_upload_fallback` / `image_ref_upload_fallback`）的站内 UUID 提前计入 10m 窗预算（保持零直接上传 `has_uploads=False` 免 `+15–25s` 休眠）；`flow_traffic_guard.observe_sdk_upload_events` 通过请求作用域 `structlog` 监听真实上传/回退/站内复用事件，`flow_session_worker.py` 与 `flow_video_worker.py` 按单次上传尝试关联 `fallback` 与 `upload_incomplete` 去重计账（单次未完成回退严格记 1 个待对账令牌，杜绝双重计数），未直接观测证实的残余或回退候选严禁标 `uploads_sent=True` 并保留 `upload_uncertain=True` 待对账语义，采用 worker 实测回执。图片和视频遇 worker 或冷启动超时且无回执时，在账本、任务 state、JSONL 同步记录直接上传与已验证 UUID 本地回退候选总数。上限大于零记 `uploads_sent=null, upload_uncertain=true`，上限为零记 `false, false`。冷启动缺上传回执且可能已经提交时，为潜在 UUID 回退上传保留预算；
  3. **`has_uploads` / `est_uploads` 精准排除站内 UUID 与共享视频 CLI 参数边界**：`flow_traffic_guard.is_media_uuid` 严格匹配本机 SDK `8-4-4-4-12` hex UUID；`flow_runner._parse_video_cli_args` / `_normalize_video_cli_tokens` 统一支持 `--opt val` 与 `--opt=val`，且 `_extract_flag_value`、`_headed_video_args`、`_stage_neutral_ref_args`、`_replace_project_in_args` 与冷启动补 `--profile` 全部严格遵守 `--` 分隔符边界（新选项插在 `--` 之前，`--` 之后一律按原样位置参数保留）；`classify_video_media_inputs` 仅允许 `start_image`/`end_image` 认领站内 UUID，显式拒绝 `reference_images` (`--ref`) 中的 UUID；图片与视频共用账号选项提取逻辑，只取独立 `--` 前最后一个 `--profile val` 或 `--profile=val`，分隔符不能作账号值。已确认零上传的复用任务记 `0` 上传令牌（仅占 `1` 提交令牌，免除 `+15–25s` 上传缓冲）；
  4. **热页签防老化默认对齐与可观测留痕**：全链路 CLI（含视频 `daemon/run/upscale --help`）/ runner / worker 默认统一对齐 `DAEMON_PAGE_MAX_MINTS`（`1.0.3` 设为 `9`，后于 `1.5.2` 放宽至 `24`）/ `DAEMON_PAGE_MAX_AGE=3300.0`；`rotate_warm_page` 的 stderr 结构化日志隔离 `OSError` 与已关闭流 `ValueError`；`flow_image_runner.py` 按会话实例原子更新整组页签快照，在新建/切换会话、波间关闭及缺页签回执失败时清旧值标缺失语义；
  5. **字面环回 IP 归一、统一有效 profile daemon 路径定位与跨波实例绑定安全关停**：`_normalize_loopback_host` 将 `"localhost"` 归一为字面 `"127.0.0.1"`（仅接受 `ipaddress.is_loopback` 字面环回 IP）并在 `_daemon_rpc` / `VideoDaemonSessionClient` 连接前统一归一，`probe_video_daemon` 锁定验证通过的 state `(host, port)` 且拒绝 pong 篡改端点；`daemon start/serve/status/stop`、探活、启动与大休统一按当前有效 `profile` 定位同一 `state`/日志路径，跨波释放客户端后保留已知 daemon 实例标识并在 `heat_rest_due` 传入 `stop_video_daemon`；`flow_video_worker` 在浏览器上下文 `__aexit__` 与 TCP server 完全关闭后的外层 `finally` 中再清理 `state`；`stop_video_daemon` 在附着已知实例（`proc=None` + `expected_pid/token/launch_id`）且缺失 `state` 时返回 `ok=False, stopped=False, identity_verified=False`（仅无预期标识的裸 CLI `daemon stop` 缺 `state` 返回已停止），Windows 强停以 `OpenProcess` 持内核句柄核验身份与创建时间后 `TerminateProcess`，非 Windows 无受控句柄平台仅保留优雅停机路径（绝不向裸 PID 发 `SIGKILL`）；`daemon serve` 与 `heat_rest_due` 强停未确认时返回 `EXIT_HARD_BLOCK` 原地停机且拒绝记录大休。
- 回滚方式：未执行自动提交，可按上述改动文件执行 `git checkout -- <file>` 后重跑 `sop_release.py --no-commit` 与 `skillctl compile`。

## [1.0.2] - 2026-12-06

### 修复
- 修复 `.agents/skills/video-recreation/scripts/flow_traffic_guard.py`、`flow_image_runner.py`、`flow_runner.py` 及对应离线单测（方案 A：解决 Flow 图片 V2 随机节拍失效与 Windows 热守护进程跨命令被杀问题）：
  - **Bug A（解除固定 `34.9s`/`59.9s` 死板锁死并补回 `last_ts`）**：`TrafficGovernor.summarize_image()` 补回缺失的 `last_ts`、`effective_finish_floor_sec`、`probe_wait_sec` 字段；`check_image_pre_submit()` 改返回 V2 节拍底线（`max(s2s_wait, finish_floor_wait, probe_wait)`，仅当调用方显式传 `--min-gap-sec > 35` 时叠加旧底线），彻底消除旧版固定 `35s`/`60s` F2S 覆盖 `_calc_gap_sleep()` 随机抖动的问题；
  - **Bug C（`i2i` 上传附加缓冲与 `has_uploads` 透传）**：新增 `image_i2i_extra_gap_min_sec=15.0` / `image_i2i_extra_gap_max_sec=25.0` 与 `--finish-floor-sec` / `--i2i-extra-gap-min` / `--i2i-extra-gap-max` 参数；`cmd_run` 显式向 `check_image_pre_submit` 与 `_calc_gap_sleep` 透传 `has_uploads=bool(job.get("refs"))`，为含参考图上传的 `i2i` 施加 `+15–25s` 随机缓冲；
  - **Bug B（Windows 共享热守护进程防杀回退与前台常驻 `daemon serve`）**：`flow_runner.py` 后台启动 `start_video_daemon` 在 Windows 优先尝试 `CREATE_BREAKAWAY_FROM_JOB`，遇宿主 Job Object 拒绝（`WinError 5`）时安全回退为 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` 并输出引导提示；同时为 `flow_runner.py` 与 `flow_image_runner.py` 统一新增前台托管子命令 `daemon serve`（启动就绪后释放 `SingleFlightLock`，供独立终端或 `IsDaemon=true` 长期跨波复用单 Chrome）；
  - 补齐 3 项离线专项回归单测（`test_v2_pre_submit_no_fixed_34_9s_lock_and_i2i_upload_jitter`、`test_windows_daemon_breakaway_and_winerror5_fallback`、`test_daemon_serve_foreground_releases_lock_and_respects_silence`）。
- 回滚方式：未执行自动提交，可按上述 5 个脚本文件直接 `git checkout -- <file>` 回滚并重跑 `skillctl compile`。

## [1.0.1] - 2026-12-06

### 变更
- 优化 `.agents/rules/flow-automation.md`、`.agents/rules/flow-image-generation.md`、`.agents/skills/flow-image-runner/SKILL.md` 及配套 `flow_*.py` 脚本（经 `sop_release.py --no-commit` 同步至 `release/antigravity-skills-v49`）：
  - 修复恢复窗口 24h Chrome 冷启计数混算死锁、离线 `doctor`/`status` `NameError` 与 P2 5 层深目录相对 `refs` 路径解析；
  - 新增热页签 `600s`（含系统休眠）空闲回收、`180–300s` 恢复期随机退避抖动、`daemon` 默认 profile 复用兼容、`thinking_level` 安全透传、`--group-by-refs` 默认开启、同项目 `media_id` 复用映射、P2 4x 默认延迟回写（`--defer-commit-4x`）及 `qc-prep` 失败场景自动产出 `人工复核清单.md`；
  - 对齐上游 `gflow-cli 0.114.0` 事实口径（旧 `labs.google` vs `flow.google.com` 4x 差异、上游退役日 `2026-12-07` 与工作区 `2026-12-05` 提前拦截、`direct_http` 边界与本工作区 `ui_automation + headed` 锁定）。
- 回滚方式：未执行自动提交，可直接 `git diff` 审阅或按文件回滚，并通过 `sop_release.py` + `skillctl compile` 还原镜像与编译头文件。

## [1.0.0] - 2026-12-06

### 新增
- 建立统一治理控制面 `governance/`（`policies.yaml`、`registry.yaml`、`decisions/ADR-0001..0004`、`contracts/`、`benchmarks/`）与统一 CLI `tools/skillctl.py`。
- 引入四类强类型关系边（`hard_dep` / `soft_ref` / `flow_next` / `policy_lock`）、编译头文件（`governance/.compiled/skill_headers.json`）及低 Token 三级懒加载查询协议（`skillctl query` / `skillctl read`）。
- 新增 C14–C22 编译器式门禁（`index.yaml` 零静默解析、ADR 锁完整性、策略单源、缓存/成本不变式、宪法预算、跨域触发词防撞、索引头文件同步、强弱边契约对齐、悬空引用与语义锚点校验）。
- 接入防迎合软硬双锁：`GEMINI.md` 变更前置纪律 + `step_and_role_gate.py` Gate E（ADR 锁保护）+ `.git/hooks/pre-commit` 全域门禁。
- 全局配置目录 `%USERPROFILE%\.gemini\config` 独立初始化 Git 仓库并完成基线提交 `56bca22`。

### 修复
- 修复 `.agents/skills/video-recreation/index.yaml` 9 处未加引号的 `[...]` YAML 标量语法错误，恢复 `sop_route.py` 与 Hook Gate D4/D5 对视频复刻业务线的识别。

### 回滚指引
- 工作区治理变更位于独立分支 `feat/skill-as-code-v1`，任意原子提交均可通过 `git revert <sha>` 秒级回滚。
- 全局配置变更位于 `%USERPROFILE%\.gemini\config`（Git 基线 `56bca22`），随时可通过 `git -C %USERPROFILE%\.gemini\config revert <sha>` 恢复。
