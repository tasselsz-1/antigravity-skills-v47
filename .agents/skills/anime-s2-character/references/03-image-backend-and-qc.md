# 03｜第 2/3 步生图后端三选一闸门与独立 `flash` 质检规范

本规范同时适用于**第二步（设定图/场景母图）**与**第三步（故事板/单帧精修）**的全部生图任务。

---

## 1. 开画前强制三选一：`codex` vs `local` vs `flow`

若用户本轮指令未明确指定生图后端，**主控/执行代理必须先调用 `ask_question` 让用户三选一**（`IMAGE_BACKEND=codex|local|flow`），严禁未经确认擅自消耗生图额度：

| 选项 | 后端标识 | 通道与机制 | 适用推荐 |
| :--- | :--- | :--- | :--- |
| **本机 Codex 独立子代理（推荐）** | `IMAGE_BACKEND=codex` | 调用 MCP `codex_image_bridge`（`codex_generate_unit` / `codex_generate_batch`）驱动本地桌面端 `codex.exe` 原生 `ImageGen`；1 张图 = 1 个全新隔离进程；局部微调可传 `resume_thread_id` + `resume_edit_instruction` 原地续聊改图 | **0 Gemini 生图额度**，批量设定图与多段故事板首选 |
| **AGY 本地内置生图** | `IMAGE_BACKEND=local` | 调用 AGY 内置 `image-generator` 子代理；严格执行外层禁读图与单次生成硬锁；并发 `≤ 2` 路 | Codex 额度紧或用户主动指定用 AGY 本地模型时使用 |
| **Google Flow 0 积分 4x 纯 1K** | `IMAGE_BACKEND=flow` | 调用工作区 [`flow_image_runner.py`](file:///<WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/flow_image_runner.py)（`--adapter anime-prompts`）；Ultra 5x **0 积分**、默认 `4x` 选优（仅占 `1/8` WAF）+ **纯 1K 原生交付** + 真 PNG 落盘 + 单波热会话 Chrome（`--session-mode auto`）+ Start-to-Start 节拍 + 满 100 tiles 自动 Project 轮换 + 日 80 次主动大休 + 双池 `auto` 路由（`hero` 设定/场景母图保 `nano-pro` 500/日、`normal` 故事板满池切 `nano2` 1,000/日）+ Playwright + 全局单飞锁 + 合并 10m `≤ 8`（非高峰弹性 `10`/高峰恢复 `6`）token + 零自动重试 | 希望 **0 积分**大批量出图、`4x` 挑优并自动剥离 `CUT` 行、挂 `episode.json` 参考图与故事板 `to-gray` 纯灰转换时使用 |

> 若用户明确表示“只要提示词，我去即梦画布手动生图”，则仅生成 `prompts/*.txt` 交用户手动落盘到 `refs/` 或 `storyboards/`，跳过自动生图调用。

---

## 2. `codex` 通道执行要点（`codex_image_bridge` MCP）

1. 先按需读 `%USERPROFILE%\.gemini\antigravity\mcp\codex_image_bridge\codex_generate_unit.json`（或 `codex_generate_batch.json`）确认参数结构。
2. 每次提交的生图 Prompt 必须附带**完整干净度与禁水印段**（严禁水印、AI 生成字样、平台 Logo、签名、二维码或非要求文字；故事板仅限每格左上角阿拉伯数字序号）。
3. 参考图以绝对路径传入 `ref_images`（跨目录自动 `--add-dir`）；成图直接落盘至 `SERIES/refs/...` 或 `epNN/storyboards/...`（故事板必须落盘 `.png` 后跑 `storyboard_ops.py to-gray` 锁纯灰）。
4. 仅当质检确认属**孤立局部瑕疵**时，可复用该单元返回的 `thread_id` 传 `resume_edit_instruction` 做单点原地修图；若属大结构/朝向/场景错误，必须新开隔离进程改词整张重算（不传问题图）。

---

## 3. `local` 通道执行要点（AGY 内置 `image-generator` 硬锁）

凡派发内置 `image-generator` 子代理，Prompt 开头**必须显式写入以下硬锁指令**：
1. **严禁调用 `read_file` 或查看任何参考图、输入图或成图**（参考图只直接以绝对路径字符串传给 `generate_image` 的 `ImagePaths` 参数）；
2. **最多只调用 1 次 `generate_image`**，拿到成图路径立即结束并返回，**严禁子代理内部看图挑刺、二次重绘或遇 `EOF`/空返回/`429` 自动重试**；
3. 并发生图严格控制在 **`≤ 2` 路**，防网关断流白扣额度。

---

## 4. `flow` 通道执行要点（Google Flow 0 积分 4x 纯 1K）

严格遵守 [`<WORKSPACE_ROOT>\.agents\rules\flow-automation.md`](file:///<WORKSPACE_ROOT>/.agents/rules/flow-automation.md) 与 [`<WORKSPACE_ROOT>\.agents\rules\flow-image-generation.md`](file:///<WORKSPACE_ROOT>/.agents/rules/flow-image-generation.md)（共享全局单飞锁、视频/图像双域合并 10m `≤ 8` [非高峰弹性 `10`/高峰恢复 `6`] token、单波持久化 Chrome 热会话 `--session-mode auto`、Start-to-Start 节拍、Playwright 引擎、零自动重试熔断、默认纯 1K 交付、满 100 tiles 自动 Project 轮换、日 80 次主动大休）：

1. **规划清单（自动适配 `anime-prompts`）**：自动剥离 `CUT` 行、挂载 `episode.json` 参考图并识别故事板输出路径：
   ```powershell
   # 第二步设定图/场景母图（hero 资产保 nano-pro 500/日）
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py plan `
     --work-dir "<work_dir>" --adapter anime-prompts --source-dir "<系列或epNN目录>" --model nano-pro

   # 第三步故事板（常规走 nano2 1,000/日，或 auto 双池分流）
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py plan `
     --work-dir "<work_dir>" --adapter anime-prompts --source-dir "<epNN目录>" --model nano2
   ```
2. **单波串行执行（`4x` 1K + 真 PNG + 零重试）**：
   ```powershell
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py run --work-dir "<work_dir>" --max-waves 1
   ```
3. **2×2 选优接触表、质检写回与故事板自动纯灰**：
   ```powershell
   # 生成每页 ≤6 张接触表供独立 flash 子代理审图挑出 pick_index（1-4）
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py qc-prep --work-dir "<work_dir>"

   # 将 4 选 1 结果写回目标路径；故事板产物自动执行 to-gray 纯灰锁死（R=G=B）
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py qc-prep --work-dir "<work_dir>" --apply-qc-result "<qc_result.json>"
   ```

---

## 5. 独立 `flash` 视觉质检与“最多自动补救 1 次”规则

1. **主窗口零看图**：主窗口不直接打开任何成图；派发 `invoke_subagent(TypeName="research" 或 "self", Model="flash")` 分批审原图（单批 `≤ 4–6` 张高清原图，严禁用多图缩略总览替代细节质检）。
2. **设定图必检 5 项**：
   - 三视图正侧背五官/发型/配色/包袋左右方位完全一致；
   - 无多手多脚、肢体融合或五指畸变；
   - 与 `series.json` 的 `look` 物理锚点 100% 吻合（眼镜/护目镜/帽子/围裙/鞋袜/道具）；
   - 场景母图无人物、无乱码文字水印、符合温馨居住密度与真实家具物理比例、中段留表演空间；
   - 无脏点/彩噪/涂抹/水印。
3. **补救上限**：每张问题图**最多自动补救 1 次**（局部编辑与整张重算合计，改名或换子代理不重置计数）；达上限仍未通过时，保留初图与补救图并落盘质检理由，交由用户裁决。
