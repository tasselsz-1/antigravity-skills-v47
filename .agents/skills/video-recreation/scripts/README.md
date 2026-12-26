# 视频复刻 SOP 后端脚本索引

执行入口及棒次约束以 [工作区 AGENTS.md](../../../../AGENTS.md)、[总控 SKILL](../SKILL.md) 及对应独立棒次 Skill 为准。此处仅索引工程符号、稳定 CLI 和测试。项目级文档见 [后端索引](../../../../docs/BACKEND_INDEX.md)。

## 1. 批次与交付 CLI

batch_ops.py 统一入口，子命令 help 与对应 cmd_* 为参数事实源。常用项目定位参数 --project-root/--project-dir、--episode/--ep；不同子命令另支持 --work-dir、--batch-dir 或 --ep-dir。

| 子命令（注册名） | 职责/关键契约 |
|---|---|
| init、fill-style | 项目/正式集骨架、确认风格与人物词回填 |
| status、phase-status | 在制目录或批次缺口；phase-status --ep-dir，写 phase_checkpoint.json |
| detect-shots、build-storyboards、slice-segments | 源视频物理切点、故事板及净参考帧；detect-shots --video |
| build-cuts、verify-cuts、verify-script-alignment | --shots-json/--output-csv、--cuts-csv；独立可信区间覆盖及 cuts.csv/提示词/待生图帧清单对齐门禁 |
| clean-source-frames、prep-historical-refs | 源帧清理、原型参考预处理 |
| plan-batches、build-char-sheets、historical-sheet | 波次/窗口 jobs.json 物化、多人合集、两阶对照表 |
| save-unit、contact、remedy-prep、finalize、organize | --jobs-file/--unit/--tool-png；--batch-dir 接触表与哈希，审核补救及正式集归位 |
| stamp-visual-audit、quota-reserve、quota-reconcile | v41_batch_guards.py 注册的审图哈希绑定、额度事务与核销 |
| build-voice-colab、voice-audit | 云端声线/配音任务包、声线批准清单及 WAV 规格/哈希 |
| pack-delivery、phase3-verify（check-delivery） | --flow-only 投喂总表前置、第三棒打包及正式集静态九项校验 |
| build-colab、build-proxy-fcpxml、build-fcpxml | 视频体检/超分任务包、代理与正式 FCPXML；时间线/画幅按现行 P4 配置 |
| phase4-verify-master、phase4-confirm-master | 母版技术门禁与人工回看确认（绑定母版 SHA） |

历史兼容入口 voice-gen、dialogue-gen、lipsync-fix 仍注册；实际调用范围由现行 P2/P3/P4 Skill 决定。门禁非零即停，保持已有别名、参数、产物路径与退出码。

## 2. 建项、云端与引擎

| 模块 | 入口/责任 |
|---|---|
| cloud_pipeline.py | onboard --project-name/--source-video；phase1（云端切片）；slice --project-root/--episode/--source-video/--cuts-csv；probe-env、mcp-test、resolve-colab-url；build-voice-colab --stage voice-ref/dialogue/both；批次/交付/P4 代理入口转发至核心模块 |
| v41_batch_guards.py | 哈希、审图盖戳、额度核销、切点与交付检查、状态机；register_v41_subparsers |
| v41_cloud_engines.py | 云端语音任务、视频处理任务及时间线/交付引擎 |
| v42_fcpxml_and_master_qc.py | FCPXML 1.9 DTD、母版音视频探针与批准 SHA 门禁 |
| v47_proxy_fcpxml.py | 720p/1080p 代理时间线、真实片段或首帧占位、已有音频引用 |
| vsr_pipeline/batch_processor.py、realesrgan_engine.py、__init__.py | 视频批处理、超分引擎及包入口 |

## 3. Flow 模块

| 模块 | 职责/稳定入口 |
|---|---|
| flow_plan_builder.py | 视频提示词、cuts.csv 与参考资产解析，分波计划 |
| flow_project_index.py | 项目索引、人物映射及引用登记 |
| flow_runner.py | 视频 CLI，doctor/plan/sync-index/register-project/setup-characters/rebind-plan/run/upscale/status/daemon；管理本地计划、状态和视频任务 |
| flow_image_runner.py | 图片 CLI，doctor/plan/run/qc-prep/upscale/status；适配任务、质量核验与落盘 |
| flow_image_adapters.py、flow_image_qc.py | 通用/P2/动漫任务适配、静态校验、质检图及进度 |
| flow_session_worker.py、flow_video_worker.py | 图片/视频会话 JSONL IPC worker，供相应 runner 调用 |
| flow_traffic_guard.py | 共享账本、互斥状态、错误状态与配额监控数据的生产维护 |

跨仓接口：flow_traffic_guard.py 维护 ~/.gemini/gflow_traffic_ledger.json（现行 version=2）及 gflow_single_flight.lock；全局 quota-cockpit 的 flow_quota/readers.py:read_ledger 只读消费 version、events、breaker、model_breakers、last_waf_ts、last_heat_rest_ts、updated_at，缺失/异常由 present/parse_error 表达。账本字段变更须同步验证读端，保持互斥和状态所有权。

## 4. SOP 事实源与生成维护链

| 路径/模块 | 所有权/命令 |
|---|---|
| [sop/ADD_SKILL.md](../sop/ADD_SKILL.md) | 接入、换模型、发布的唯一维护入口说明 |
| ../sop/facts.yaml、models.yaml、deprecated.yaml、registry.yaml | 流程事实、模型与废弃规则、登记表 |
| sop_registry.py | load_registry/load_models/load_facts/load_deprecated/load_all、路径解析及回退 |
| sop_add_skill.py | skill_path 预览冲突，获准后 --apply |
| sop_autofix.py | 自动 Markdown 区块与常量回退渲染 |
| sop_lint.py | C01–C12 静态检查；常规验收只读，预期 0 error；授权维护才使用 --fix |
| sop_release.py | --version、--dry-run 预检，批准后正式发布 |

AGENTS.md 的 SOP:BEGIN/END 自动区块、_sop_fallback.py、registry.yaml 生成内容由既有维护链更新，严禁手改。禁止修改 lint 规则/基线规避错误。保持 v41/v42/v47 历史前缀、公共 CLI 及导入兼容。

## 5. 回归命令

PowerShell 7，从 W = <WORKSPACE_ROOT> 执行。按实际测试环境准备 Python、PyYAML、媒体处理依赖（FFmpeg/ffprobe、Pillow 等），逐条记录退出码，实际服务/云端生成须另行授权。

~~~powershell
Set-Location '<WORKSPACE_ROOT>'
python -B '.agents/skills/video-recreation/scripts/sop_lint.py'
python -B -m unittest discover -s '.agents/skills/video-recreation/tests' -p 'test_*.py' -v
python -B '.agents/skills/video-recreation/tests/verify_all_fixes.py'
python -B '.agents/skills/video-recreation/scripts/test_flow_image_automation.py'
python -B '.agents/skills/video-recreation/scripts/test_flow_plan_and_runner.py'
python -B '.agents/skills/video-recreation/scripts/run_v42_regression_suite.py' --out-json "$env:TEMP/backend_sop_regression.json"
python -B '.agent-tasks/v47-omni-character-and-native-speech-upgrade/test_v47_upgrade_new_features.py'
~~~

tests/ 包含 test_sop_registry.py、test_sop_lint.py、test_p2_wiring_and_extensions.py、test_p3_autofix_and_fallback.py、test_p4_add_skill_and_release.py、test_legacy_verify_23.py；维护新增文档须通过原 lint（含相对链接与自动区块检查）。
