# LibTV MCP 后端

Python 3.11 标准库实现，外部依赖 libtv CLI（媒体探测按需 ffprobe）。全局 ~/.gemini/config/mcp_config.json 中 libtv 注册为 Python -u <WORKSPACE_ROOT>/tools/libtv_mcp/server.py。保留入口、stdio framing、工具名及字段。

## 模块职责

| 文件 | 职责 |
|---|---|
| server.py | MCP JSON-RPC stdio，TOOLS/inputSchema 与 handle_json_rpc/_call_tool |
| libtv_client.py | 账号/目录、画布、生成/暂存、节点/下载编排 |
| schema_engine.py | 模型目录、动态 Schema、媒体参数校验与归一化 |
| episode_parser.py | 剧集资产/提示词解析、Mixed 槽位与分段计划 |
| v47_adapter.py | 第三棒投喂总表及通道解析 |
| cli_transport.py | CLI 进程、结构化错误、互斥锁 |
| errors.py | 统一异常类型、code/retryable/exit_code/cli_code |
| __init__.py | 公共重导出与版本 0.1.0 |

## MCP 工具

工具名均以 libtv_ 为前缀。完整输入类型、默认值、约束见 server.py 的 TOOLS 与 _GENERATION_COMMON_PROPS。

| 后缀 | 关键入参 | structuredContent 业务回执 |
|---|---|---|
| account_info | refresh | 账号回执 + is_vip |
| list_projects | page、page_size、name、team_id | projects、count、page、page_size |
| list_models | modality、refresh | models、count、modality |
| get_model_schema | model 必填、modality、summarize、refresh | 模型 Schema/摘要 |
| parse_episode | episode_dir 或 delivery_manifest / project_root+episode、channel、segment_id、include_pending | 剧集总览或单段计划（rendered_prompt、mixed_slots） |
| generate_video | prompt 必填、model、mode、settings、aspect/duration/resolution/enable_sound、initial_frame/end_frame、images/audios/videos、mixed_slots | 生成回执 |
| generate_image | prompt 必填、model、mode、settings、aspect/resolution/count/output_format/quality/background、images | 生成回执 |
| generate_episode_segment | segment_id 必填、剧集来源、channel、model、mode、settings、include_pending | 分段生成回执 |
| list_nodes | project_id 必填、group | project_id、nodes、count |
| node_status | project_id、node_id 必填 | 节点状态/参数及输出 |
| download | project_id、node_id、out_file 必填、min_bytes、timeout | project_id、node_id、file_path、文件大小 |
| delete_node | project_id、node_id 必填 | deleted、project_id、node_id、stdout（删除节点） |

生成共享参数 project_id/project_name、node_name、x/y、out_file、without_ai_watermark、dry_run、stage_only、timeout。settings 显式字段优先，reference_images/audios/videos 为对应集合别名，尾帧需首帧。生成回执 status=dry_run（validation、argv_preview、slots、warnings）/staged/completed（project_id、node_id、validation、uploads、argv、warnings；completed 附 run、download）。dry_run 为本地校验，stage_only 创建暂存节点，真实推理有外部副作用。

## 传输与错误

- UTF-8 NDJSON 或 Content-Length framing，JSON-RPC 2.0；initialize/ping/tools/list/tools/call，通知无响应，stdin EOF 退出 0。
- _tool_result 包装 content[{type,text}]、isError=false，字典另含 structuredContent；工具异常 isError=true，业务 payload 含 ok=false、error_type、code、retryable、message、details、cli_code，可含 exit_code。
- errors.py 默认 code：LIBTV_ERROR、INSUFFICIENT_CREDITS、SCHEMA_VALIDATION_ERROR、SINGLE_FLIGHT_BUSY、CLI_ERROR、AUTH_ERROR、DOWNLOAD_ERROR、EPISODE_PARSE_ERROR；非业务异常 FILE_NOT_FOUND/INVALID_ARGUMENTS/INTERNAL_ERROR。
- JSON-RPC 协议错误 -32700/-32600/-32601/-32602/-32603。CLI 非零由 cli_transport.py 包装成类型化异常；服务进程与单次业务失败分离。

## 环境及离线检查

变量名 LIBTV_BIN、LIBTV_LOCK_FILE、LIBTV_OFFLINE_SCHEMA_DIR、PYTHONIOENCODING、PYTHONUTF8。由用户/全局 MCP 注入；不在文档存放凭据。运行器关联 .agents/skills/libtv-video-runner/scripts/libtv_runner.py。

从 W 执行无外部推理的语法/工具列表冒烟（应退出 0）。

~~~powershell
python -B -c "import pathlib; [compile(f.read_bytes(),str(f),'exec') for f in pathlib.Path('tools/libtv_mcp').glob('*.py')]"
python -B -c "from tools.libtv_mcp.server import handle_json_rpc; r=handle_json_rpc(None,{'jsonrpc':'2.0','id':1,'method':'tools/list'}); assert len(r['result']['tools'])==12"
~~~

现存模块未发现标准 tests/。历史 CLI 工单含实际外部调用，联调按授权执行；通用回归见 [后端索引](../../docs/BACKEND_INDEX.md)。
