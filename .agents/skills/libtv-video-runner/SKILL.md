---
name: libtv-video-runner
description: "LibTV MCP与剧集批量出片执行器：画布0积分暂存、槽位装配与JSONL断点续跑。触发：「LibTV生视频」「LibTV生图」「libtv出片」「LibTV批量生视频」「LibTV剧集出片」「LibTV画布暂存」「第三棒LibTV」「libtv-video-runner」。"
---

# LibTV 视频/图像生成与剧集批量出片（`libtv-video-runner`）

<!-- anchor: redlines -->
> **🛑 绝对红线（0 误扣 · 单飞防并发 · 遇错即停）**：
> 1. **必须先校验再执行**：标准流程 **`doctor` → `--dry-run`（0 积分预览）→ 可选 `--stage-only`（0 积分暂存）→ 分波 `--max-count` 实跑**。
> 2. **跨进程单飞锁 + 零自动重试**：所有 `--run` 计费调用强制持有单飞锁（`~/.libtv/libtv_mcp_run.lock` / `SingleFlightLock`），单条失败**零自动重试**，绝不双扣积分。
> 3. **硬熔断停机**：遇到 `InsufficientCreditsError`（`cli_code=1200000136` / “算力不足”）立即写入账本并停机（CLI 返回码 **`2`**），即使开启 `--continue-on-error` 也**绝不**跳过；锁冲突立即停机（返回码 **`3`**）。
> 4. **VIP 与水印门禁**：仅当 `account_info` 中 `activeAccount.memberAccount.effective === true` 时才传 `--vip`；非 VIP 严禁传 `--vip`；默认开启 `--without-ai-watermark`。

---

## 一、双通道选型（MCP 交互 vs CLI 批量）

| 使用场景 | 推荐通道 | 说明 |
| :--- | :--- | :--- |
| 单条视频/图像生成、查账号/模型/Schema、画布节点增删查、单段试跑 | **MCP `libtv_*`（12 工具）** | 适合对话内交互调参、单点试错与结果核验 |
| 整集分段批量出片、JSONL 断点续跑、多波次 `--max-count` 控制、V4.7/anime 目录落盘 | **CLI `scripts/libtv_runner.py`** | 纯 Python 3.11 标准库，直接复用 `tools.libtv_mcp`，每段即时 `fsync` 落盘 |

---

## 二、12 个 MCP 工具速查与 `gflow` 参数对照

### 1. MCP 工具清单（`tools/libtv_mcp/server.py`）

| 类别 | 工具名 | 积分 | 核心用途 |
| :--- | :--- | :---: | :--- |
| 只读查询 | `libtv_account_info` | 0 | 查询登录身份与 `is_vip` 状态 |
| 只读查询 | `libtv_list_projects` | 0 | 分页列出画布项目 UUID 与名称 |
| 只读查询 | `libtv_list_models` | 0 | 列出 `video` / `image` / `all` 模型目录 |
| 只读查询 | `libtv_get_model_schema` | 0 | 查询模型各模式动态 Schema（默认返回精简摘要） |
| 只读查询 | `libtv_parse_episode` | 0 | 解析独立剧集目录或 V4.7 第三棒投喂总表（`project_root`+`episode` / `delivery_manifest`，默认 `channel="seedance"`）、待核门禁、`{{Mixed 1..N}}` 与渲染提示词 |
| 只读查询 | `libtv_list_nodes` / `libtv_node_status` | 0 | 查看画布项目节点列表 / 单节点状态与输出 URL |
| 生成/预检 | `libtv_generate_video` | 0* / 计费 | 视频生成（支持 `dry_run` / `stage_only` 0 积分） |
| 生成/预检 | `libtv_generate_image` | 0* / 计费 | 图像生成（支持 `dry_run` / `stage_only` 0 积分） |
| 生成/预检 | `libtv_generate_episode_segment` | 0* / 计费 | 解析独立剧集目录或 V4.7 第三棒投喂总表的指定分段并按 `Mixed 1..N` 序提交（默认拦截待核与占位符未填分段） |
| 媒体/清理 | `libtv_download` / `libtv_delete_node` | 0 | 去水印下载并校验 `size > min_bytes` / 删除画布节点 |

<!-- anchor: params -->
### 2. `gflow` 风格快捷参数映射（`settings` 显式传参优先级更高）

- **视频快捷参数**：`aspect` → `ratio`/`aspect_ratio`、`duration` → `duration`、`resolution` → `resolution`、`enable_sound` → `enableSound`/`audio`、`initial_frame` + `end_frame` → 自动并入 `images` 首部（均存在且未指定 `mode` 时自动推断 `frames2video`）、`reference_images`/`reference_audios`/`reference_videos` → `images`/`audios`/`videos`。
- **图像快捷参数**：`aspect`、`resolution`、`count`、`output_format`、`quality`、`background`。

---

## 三、`libtv_runner.py` 常用命令与落盘布局

```powershell
$RUNNER = "<WORKSPACE_ROOT>\.agents\skills\libtv-video-runner\scripts\libtv_runner.py"
$EP_DIR = "<EPISODE_DIR>"
```

### 1. 0 积分体检、模型与剧集核验
```powershell
python $RUNNER doctor --json
python $RUNNER models --modality video --json
python $RUNNER schema "Vidu Q4 Preview" --json
python $RUNNER inspect-episode $EP_DIR --json
python $RUNNER inspect-episode $EP_DIR --segment segment_02 --json
```

<!-- anchor: upload -->
### 2. 批量剧集（`batch`）：双数据源（V4.7 第三棒直连 / 独立集目录）、3 种落盘布局与 JSONL 断点续跑
- `video-recreation`（默认）：`<out_dir>/原始生成视频/segment_XX.mp4`（V4.7 模式下 `--out-dir` 默认自动指向 `<项目根目录>/中间文件/在制工作区/<episode>`，与 `flow_runner.py` 产出直接合流）
- `anime`：`<out_dir>/<episode_tag>/clips/SXX.mp4`（缺省从 `第6集` / `ep06` 自动推断 `ep06`）
- `flat`：`<out_dir>/segment_XX.mp4`

#### 模式 A：无缝承接视频复刻 V4.7 第三棒（即梦生视频之后 · 推荐）
直接消费 [`video-recreation-p3`](../video-recreation-p3/SKILL.md) 落盘的 `第三棒_视频推流投喂总表.json`（默认 `--channel seedance` 仅筛即梦/Seedance 片段，绝不误跑 Flow 段；自动转换 `@图片N/@音频N -> {{Mixed k}}` 并剥离 `video_assets` 代码块；若 `placeholders_check.ready_for_push=false` 自动标记 `pending` 阻断）：

```powershell
# ① 0 积分查看第三棒投喂总表入选段与槽位绑定
python $RUNNER inspect-episode --project-root "<项目根目录>" --episode "第01集" --channel seedance --json

# ② 0 积分 dry-run 预检（也可改传 --delivery-manifest "<.../第三棒_视频推流投喂总表.json>"）
python $RUNNER batch --project-root "<项目根目录>" --episode "第01集" --channel seedance --model "Wan 3.0 Prime" --dry-run --json

# ③ 0 积分画布暂存（上传素材+建节点不触发 --run，供画布复核后运行）
python $RUNNER batch --project-root "<项目根目录>" --episode "第01集" --channel seedance --model "Wan 3.0 Prime" --project-name "<项目_第01集_LibTV>" --stage-only --json

# ④ 分波实跑直出至 <项目根目录>/中间文件/在制工作区/第01集/原始生成视频/segment_XX.mp4（需全集通跑可传 --channel all）
python $RUNNER batch --project-root "<项目根目录>" --episode "第01集" --channel seedance --max-count 3 --model "Wan 3.0 Prime" --project-name "<项目_第01集_LibTV>" --json
```

#### 模式 B：独立标准化集目录（`--episode-dir`）
```powershell
# ① 0 积分 dry-run 预检（不污染正式断点账本）
python $RUNNER batch --episode-dir $EP_DIR --segments 1,2,3 --model "Wan 3.0 Prime" --dry-run --json

# ② 0 积分画布暂存（上传+建节点不触发 --run，自动纵列防重叠 --base-x 920 --step-y 420）
python $RUNNER batch --episode-dir $EP_DIR --segments 1-3 --project-name "SampleSeries_EP06" --stage-only --json

# ③ 分波实跑（--max-count 3 控制单波上限，自动跳过已完成且 >1024B 的分段）
python $RUNNER batch --episode-dir $EP_DIR --segments 1-12 --max-count 3 --project-name "SampleSeries_EP06" --layout video-recreation --json

# ④ 查看断点账本状态（CLI 与 MCP 默认共用 .libtv_submission_ledger.jsonl，自动兼容旧 .libtv_runner_ledger.jsonl）
python $RUNNER status --episode-dir $EP_DIR --json
```

<!-- anchor: generate -->
### 3. 单条生成与独立下载
```powershell
python $RUNNER generate-video --prompt "..." --model "Vidu Q4 Preview" --mode mixed2video --aspect 16:9 --duration 5 --enable-sound on --image "<img.png>" --dry-run --json
python $RUNNER generate-image --prompt "..." --model "Lib Image 2.6 Pro" --output-format png --dry-run --json
python $RUNNER download --project-id <PID> --node-id <NID> --out-file ".\out\clip.mp4" --json
```

<!-- anchor: download -->
### 4. CLI 退出码与 JSONL 断点字段约定

| 退出码 | 含义 | 处理策略 |
| :---: | :--- | :--- |
| `0` | 执行成功（含断点自动跳过 `skipped`） | 继续下一波或交付下游 |
| `1` | 参数/Schema/Parse/下载或普通 CLI 错 | 默认立即停机；仅非熔断错误可配合 `--continue-on-error` |
| `2` | **`InsufficientCreditsError` (`1200000136`)** | **硬熔断**：写账本后强制停机（`--continue-on-error` 不可跳过） |
| `3` | **`SingleFlightLockError`** | **硬熔断**：跨进程锁占用，写账本后强制停机 |

- **JSONL 断点续跑账本**（CLI 与 MCP 统一默认 `<out_dir>/.libtv_submission_ledger.jsonl`，并平滑兼容读取历史 `.libtv_runner_ledger.jsonl`）：每段完成后即时 `flush + fsync` 写入 `ts`、`segment_id`、`request_fingerprint`、`exec_mode`、`status`、`model`、`mode_type`、`project_id`、`node_id`、`out_file`、`size_bytes`、`error_code`、`cli_code`、`retryable`、`warnings`。
- **续跑判定**：`--dry-run` 默认不写入正式账本；实跑时仅当最新正式记录为 `completed` **且**目标 `out_file` 存在 **且** `size > 1024 B`（且未传 `--force`）才自动跳过；文件丢失或过小会自动重跑。
- **任意模型专属透传**：遇到未列在快捷参数中的模型专有字段（如 `duration_auto`、`gif`、`hdr`、`searchEnabled`），使用可重复 `--set key=val`（自动解析 JSON/bool/int/float/str）。

---

## 四、实测跨模型避坑速查（Schema 动态校验已自动覆盖主要映射）

| 模型 | 关键字段与实测约束 |
| :--- | :--- |
| **Wan 3.0 Prime** | 分辨率须用**大写** `480P` / `720P` / `1080P`（`SchemaEngine` 自动大小写映射），支持 `mixed2video` 与 `enableSound`（CLI 枚举 `on`/`off`，兼容传 `true`/`false`） |
| **Vidu Q4 Preview** | 宽高比字段为 `aspect_ratio`、声音开关为 `audio`（`on`/`off`）；`excludeModeTypes` 含 `text2video`（**无纯文生视频**）；`singleImage2video` 仅支持 `auto`，`16:9` 需用 `mixed2video`；`vip_required=True` |
| **Kling 4.0** | `mixed2video` 比例字段为 `ratio_auto`（映射 `-s ratio=...`），参考音频限 **`5–30s`**（视频 `3–30s`）；`720p` 禁 `HDR`（自动回退 `sdr`） |
| **Seedance 2.5** | `mixed2video` 使用 `duration`（`4–30s`），`videoEdit2video` 模式时长字段为 `duration_auto`（映射 `-s duration=0`） |
| **Lib Image 2.6 Pro** | 常规出图传 `png`/`jpeg`/`webp`；当 `output_format=gif` 时动态激活 `frame_size`/`frame_count`/`frame_duration_ms`（`768x768` 下 `frame_count` 上限覆盖为 `12`） |
| **非 VIP 下载提示** | 非 VIP 账号 `libtv download --without-ai-watermark` 可能在 `stderr` 输出良性 `add-libtv-video-watermark` 404 回退日志，只要 `exit=0` 且文件落盘 `size > 1024 B` 即视为成功 |

---

## 五、标准化剧集资产目录约定与门禁说明

- **标准目录结构**：
  - 提示词主稿：`*_视频提示词.md`（以 `## segment_XX｜本段0–Ns` 分段，可包含 `【全局设定】` 与 `镜头NN` 动作/台词/音效）；
  - 角色母图：`人物/`（含 `C01_...` / `EPXX_...` 命名，支持全身优先、服装关键词打分与 `_vN` 版本择优）；
  - 角色声线：`声线/`（如 `C01_沈砚_声线参考_v1.wav`，按本段开口角色自动匹配）；
  - 分镜关键帧：`首尾及关键帧/segment_XX/`（如 `镜头01_首帧.png`、`镜头03_尾帧.png`，按 `(镜头号, 首帧/中帧/尾帧, 文件名)` 保序）；
  - 目标回盘目录：`video-recreation` 输出到 `<out_dir>/原始生成视频/segment_XX.mp4`，`anime` 输出到 `<out_dir>/epNN/clips/SXX.mp4`。
- **`{{Mixed 1..N}}` 槽位秩序**：`episode_parser` 按段落出场角色、关键帧与说话人自动生成有序 `mixed_slots`，并在生成节点时注入 `-s mixedListOrder=[...]` 与 `--left <nodeKey>`，保证提示词内 `{{Mixed 1}}` 与上传节点 100% 一一对应。
- **`> 待核，暂缓提交：` 门禁**：带该标记的分段状态为 `pending`，默认在 `inspect-episode`、`batch` 与 `libtv_generate_episode_segment` 中被跳过或硬拦截；仅在人工核验资产后传入 `--include-pending` 才允许预览或提交。
- **单波防重叠排版**：`batch` 默认使用 `--base-x 920 --base-y 0 --step-y 420`，将生成的视频节点沿左侧素材列右侧纵列排布，避免画布节点重叠。
- **验证基准与线上保护**：日常本地验证仅使用 `doctor`、`models`、`schema`、`inspect-episode` 与 `--dry-run`（0 积分）；严禁在未获明确授权时向线上历史画布执行 `--run` 或修改/删除已有节点。
