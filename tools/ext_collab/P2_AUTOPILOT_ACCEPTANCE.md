# P2 自动化交付与验收报告

## 验收结论

包接入、候选审图、人工复核、批次归档与 P4 资产台账可在本机交付台使用。参考齐备的单元进入 `WAITING_CANDIDATES`；缺原片的单元停在 `WAITING_REFERENCE`，补齐后可重新接入。现有生成端交付四张图后，交付台开始审图。单镜通过后执行 `save-unit`；整批就绪后生成联系表，操作员对联系表给出独立终检结论后触发 `finalize`。

原工单的“上传后由 Flow 自动出四张图”尚未达成。当前没有自动启动 Playwright、防 WAF 多号派单、熔断后切号续作、42 自动重投或 46 自动切模型。每次补救与人工重绘会发布单独的本地交接清单、提示词和输出目录。实际向服务端发起生成仍需由生成端完成。规划器引入的账号开关、容量分配与节奏配置面向离线计划。P4 提供只读复用预检，720p 出片与 1080p 超分仍待接入。本次验收没有部署生产服务。

## 日常使用

下列命令从仓库根目录运行，将 `$ep` 替换为实际单集工作目录，将 `$package` 指向当前项目内的包。

```powershell
python tools/ext_collab/ext_bridge.py desk --episode-dir $ep --p2 --port 18766
python tools/ext_collab/ext_bridge.py p2-enqueue --episode-dir $ep --package-path $package
python tools/ext_collab/ext_bridge.py p2-autopilot-status --episode-dir $ep
python tools/ext_collab/ext_bridge.py p2-ledger-sync --episode-dir $ep
```

交付台与 QQ 机器人都默认使用本机 18765 端口。同时启用两者时，可如上让交付台监听空闲的 18766 端口，让 QQ 使用 18765。需要在线投递时为 `p2-enqueue` 加 `--desk-url http://127.0.0.1:18766`。离线 CLI 直接写入持久队列，交付台启动后消费。

### 包接入与人工操作

| 接口 | 契约 |
| --- | --- |
| `POST /api/p2/autopilot/ingest` | 用 `X-Desk-Token` 鉴权。支持 JSON 项目内路径、原始 ZIP、multipart 的 `file` 字段。HTTP 上传请求上限 64 MiB。较大 ZIP 可在项目内通过路径提交，压缩文件上限 500 MiB。成功返回 HTTP 202 和入队明细。 |
| `account_assignments` | JSON 结构为 `{"profile":[{"units":["unit_id"],"project_id":"...","work_dir":"..."}]}`，后两项可省略。已知项目要求同账号的容量快照。CLI 可将 JSON 或 JSON 文件路径交给 `--assignments-json`。 |
| `InboxWatcher` | 在控制台启用监控后，向单集工作区的 `_p2_inbox/` 放入 ZIP 或 `.jobpack.json`。指针例为 `{"source_path":"项目内相对目录"}`。文件大小和修改时间稳定后处理，成功移入 `processed/`，失败移入 `rejected/`。 |
| `GET /api/p2/autopilot/state` | 当前单集的进度、批次、配置、账号、人工队列。状态保存在 `_ext_handoff/p2_autopilot_state.json`，人工队列另有 JSON 视图。 |
| `POST /api/p2/autopilot/control` | `pause`、`resume`、`config`、`account`、`rescan` 和 `review_batch`。批次终检需要批次名、明确结论和理由。 |
| `POST /api/p2/review/decide` | `action=pick` 采用 1–4 中指定编号。 `action=redraw` 创建新轮次，可用 `keep_base_index` 指定局部修改底图。 |
| `GET /api/p2/ledger`、`POST /api/p2/ledger/sync` | 分别读取已发布台账、从单集数据重建 JSON 与 Markdown。 |

### 审图与归位

Codex 默认使用 `gpt-6.2-astra`、`high`、并发 4，可设 1–8。Node 通过现有核心的 `runCodex` 传图、`add_dirs=[project_dir]`、`sandbox="read-only"`、`sandbox_permissions=["disk-full-read-access"]` 和 `output_schema_file`。完整提示词内联。模型响应需通过结构、编号与单元身份校验。`openai_api` 保留既有适配器。单元需人工复核时，Web 保留四张原候选、理由与推荐，QQ 可选发送五格对比图。QQ 服务离线时可在 Web 继续处理。

在来自同一真实本机项目的 `flow_image_state.json` 中，候选路径、编号和媒体 ID 应一一对应。仅有按 `.flow_raw_*_1.jpg` 至 `_4.jpg` 命名的文件时也可审图；缺少站内媒体映射的资产保留本地归档，不能零上传复用。入包不会信任 ZIP 附带的旧定稿凭据。

### 本地补救、回执与告警

首次自动审图给出 `REMEDY` 时，单集状态会发布含 `revision`、`origin`、`candidate_dir`、`state_dir` 和 `prompt_path` 的 `redraw_request`。保留底图时保存经 SHA-256 核对的独立副本，在原账号、原项目且媒体身份有效时同时记下媒体 ID。撤底重绘使用原始提示词和本轮人工意见。再次自动审图仍需补救时进入人工队列。

生成端交付候选后，审图使用当轮提示词和底图。人工选定后，归位层执行真实 `remedy-prep` 校验并生成该镜补救作业，随后执行 `save-unit`。联系表和 `finalize` 采用补救轮次的回执，正式台账保留原候选摘要。人工修改意见和本地作业清单本身都不能证明已经发生远端生成或零上传。

本地回执出现硬停止时，交付台核对单元的账号与项目归属，冻结对应待办并告警。关停既有外部会话前会重新读取可信本机账本，只有确认该账号仍受限才调用原执行器的定向停止命令。Web 账号卡可查看镜头、退出码与关停回执。归属无法核实时保留人工对账门禁。其他健康账号已落盘的候选仍可审图。

退出码 42 保持等待后续本地回执，46 将该单元转人工处理，49 检查四个候选及其可读性后再决定是否审图。上述步骤均不发起生成端重投或切换账号。

### 台账与视频预检

每次选定后，单集工作区的 `p2_p4_asset_ledger.json` 为事实源，同目录的 `{ep}_P2定稿与P4复用资产台账.md` 由其渲染。JSON 与 Markdown 各自使用原子替换。进程在两次替换之间退出时，可执行台账同步恢复 Markdown。

P4 要求同号同项目、模式 I2V、项目格数 ≤80、正式 PNG 与原始候选有可复核的摘要和像素关系，以及有效的非 stale 媒体 ID。可用的 SQLite 资产表只读查询。手动改图、缺少模式、缺少归属或超出容量均会留下门禁理由。视频预检另外读取账号的跨模态冷却。实际 Google Drive 虚拟盘 ACL、Model 服务回执、现场 QQ 收图和真实 Flow 账号运行均未在线验证。

## 验证记录

所有模型与 QQ 传输均在测试中模拟。本机 HTTP 路径使用临时端口，真实批次命令仅处理临时单集。

| 命令 | 退出码 | 结果 |
| --- | ---: | --- |
| `python -m unittest discover -s <WORKSPACE_ROOT>\tools\ext_collab\tests -p "test_*.py" -v` | 0 | 发现 393 项，通过 392 项，按既有规则跳过 1 项，67.471 秒 |
| `python -B <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\test_flow_image_automation.py` | 0 | 85/85，27.700 秒 |
| `python -B <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\test_flow_account_isolation.py` | 0 | 9/9，0.051 秒 |
| `git diff --name-only -- .agents/` | 0 | 无输出。`git status --short -- .agents/` 的唯一条目仍是开工前已有的 `?? .agents/_archive_skills/`。 |

全量套件跳过的用例是 `test_p2_round1_negative_gates_real_blackbox_and_round2_fallback`。跳过条件来自原测试。旧视频测试的第二个模拟客户端原本依赖机器凭据，本次补齐测试占位值；旧 P2 模拟生成测试原本受运行中账号锁影响，本次在临时目录覆盖持锁和释放两个分支。

额外的两次端到端验证均通过真实的本机 HTTP 入口上传 ZIP，使用模拟模型与无网络通知器。自动 PASS 采用 #2；人工复核流程从受鉴权媒体路由读回五格 PNG，随后采用 #3。两条链路都执行真实的 save-unit、contact 和 finalize。最终批次均为 FINALIZED，正式 PNG 摘要均与台账一致。

Node 桥接离线 doctor 能定位本机原生 Codex；桥接测试使用模拟核心回执。前端 JavaScript 已编译，控件交互已通过内存 DOM 验证，尚未进行真实浏览器视觉验收。

本轮新增的双镜头 HTTP 回归以真实 ZIP 入队，使用临时目录中的夹具交付候选。一镜直接 PASS；另一镜触发一次自动补救，补救仍需修改后由人工撤底重绘，最后采用 #3。测试实际执行 `remedy-prep`、`save-unit`、`contact`、`finalize`，并按两镜各自的原候选和正式 PNG 核对 SHA-256。外部 Flow、模型与 QQ 未在线调用。

## 全部变更文件

| 绝对路径 | 用途 |
| --- | --- |
| `<WORKSPACE_ROOT>\tools\ext_collab\adapters\codex_sol_adapter.py` | 两个四候选审图适配器、参数与输出校验 |
| `<WORKSPACE_ROOT>\tools\ext_collab\adapters\codex_sol_qc_bridge.mjs` | Node 桥接与结构化回执读取 |
| `<WORKSPACE_ROOT>\tools\ext_collab\adapters\p2_qc_schema.json` | 四候选严格输出 Schema |
| `<WORKSPACE_ROOT>\tools\ext_collab\ext_bridge.py` | 包入队、状态和台账命令 |
| `<WORKSPACE_ROOT>\tools\ext_collab\ext_desk.py` | 鉴权 HTTP、上传接收与服务生命周期 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_asset_ledger.py` | 单元归位、真 PNG、台账同步与五重门禁 |
| `<WORKSPACE_ROOT>\tools\ext_collab\P2_AUTOPILOT_ACCEPTANCE.md` | 本报告 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_autopilot_planner.py` | 离线容量规划和项目归属 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_autopilot.py` | 单集状态机、审图并发、复核、归档与插件注册 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_desk.py` | 旧交付台兼容层与新部件挂载 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_flow_daemon_mgr.py` | 已知账号的本地账本与跨模态预检 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_notifier.py` | 五格图、通知去重、看板与可选 QQ |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_pack_ingest.py` | 包校验、批次发布与收件箱 |
| `<WORKSPACE_ROOT>\tools\ext_collab\p2_ui.html` | 控制台、人工复核与资产台账 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_aspect_ratio_repair_thoughts.py` | 为既有视频测试中的第二个模拟客户端补上占位凭据 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_asset_ledger.py` | 摘要、来源、归属、并发与五项门禁 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_autopilot_http.py` | HTTP、上传、CLI、鉴权与服务启动 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_autopilot_planner.py` | 离线容量规划与只读冷却检查 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_autopilot.py` | 跨模块流程、重启与人工决策 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_codex_sol_adapter.py` | 模型参数、真实 Node 桥接夹具与 Schema |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_desk.py` | 用测试自己的单飞锁同时验证锁定和解锁分支 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_notifier.py` | 五格图与模拟 QQ 通知 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_pack_ingest.py` | 三种包、路径约束、去重与收件箱 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_candidate_handoff_http.py` | 真实 HTTP 与批次命令下的多轮回流 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_flow_observations.py` | 受限账号本地回执与隔离、关停及告警 |
| `<WORKSPACE_ROOT>\tools\ext_collab\tests\test_p2_redraw_rounds.py` | 补救身份、轮次目录及定稿回执 |
