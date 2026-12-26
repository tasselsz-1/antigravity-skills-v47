---
name: anime-pipeline
description: AI动漫六步总控路由（S1–S6与B2/B3全走sop_route索引）。触发：「动漫流水线」「动漫六步」「动画总控」「第一/二/三/四/五/六步」「原视频生剧本」「角色生成」「剧本生分镜」「画故事板」「即梦转H3」「网盘上传」「Colab生视频」「分叉点2」「分叉点3」「即梦验片」「动漫Flow出片」「anime-s1..s6/b2/b3」。
---

# AI 动漫六步模块化生产总控（`anime-pipeline`）

本 Skill 是轻量总控路由器，只负责**查工程状态、识别分叉路线与按步精准派单/直达**，不重复堆砌各步骤业务细则。

> **保留兼容说明**：现有旧版 `kids-science-script`、`ai-anime-series` 与工作区 `h3-chupian` 原样保留作兼容备份；本体系是面向全流程解耦的正式拆分版，文件目录与工程格式 100% 向下兼容。

---

## 一、六步主线 + 分叉点 2 / 3 架构总览
<!-- anchor: overview -->

```mermaid
flowchart TD
    S1["第一步：anime-s1-script<br/>原视频生剧本（拆解重构 / 纯原创 12×15s）"]
    S2["第二步：anime-s2-character<br/>单集增量建库（角色 + 场景母图 + series.json + 可选音色）<br/>已有复用 · 缺口新建 · codex / local / flow 三选一"]
    S3["第三步：anime-s3-storyboard-jimeng<br/>剧本生分镜板（纯黑白灰阶）与 18 槽位即梦提示词"]
    S4["第四步：anime-s4-jimeng-to-h3<br/>即梦提示词转 H3 提示词 + 硬校验 + 打包 manifest.json（0 GPU）"]
    S5["第五步：anime-s5-drive-upload<br/>网盘上传（rclone → Google Drive + 远端核验 + upload_receipt.json，0 GPU）"]
    S6["第六步：anime-s6-colab-video<br/>Colab G4/H100 无损出片 + 强制关机归零 + 抽帧质检拼接"]
    B2["分叉点 2：anime-b2-jimeng-video<br/>即梦/Dreamina 画布出视频（480p→超清）+ 抽帧质检 + 补拍拼接"]
    B3["分叉点 3：anime-b3-flow-video<br/>Google Flow Omni 分段出片（≤10s折扣/纯彩6图）+ 硬切拼接 + flash质检封板"]

    S1 --> S2 --> S3
    S3 -->|"分叉点 1：走 MiniMax-H3 + Google Drive + Colab（单段 ≤15s）"| S4 --> S5 --> S6
    S3 -->|"分叉点 2：走即梦 Seedance 画布（单段 ≤30s）"| B2
    S3 -->|"分叉点 3：走 Google Flow Omni（≤10s 折扣分段 · flow_video_adapter 解耦）"| B3
```

---

## 零、先查索引（全流程 S1–S6 + B2 / B3 必走）

1. 收到任意动漫步骤（S1–S6 或 B2 / B3）需求时，**先运行索引命令**：
   ```powershell
   python "$HOME\.gemini\config\tools\sop_route.py" "<用户需求>"
   ```
2. **只读输出列出的文件**（`CARD.md`、`references` 与跨步联动文件），严禁直接通读未命中的步骤卡。
3. **本步完成后再运行 `sop_route.py <next>`** 查下一步必读文件。
4. **被派工的工人跳过本节**：若你是被派单的执行工人，只读派单明确指定的卡即可。

---

## 二、起手第一步：一键查状态，只加载当前单步卡

若用户给出系列/剧本目录但未明说从第几步开始，先运行状态检查脚本确定当前落盘进度（**严禁一次性通读下游 7 步参考文档**）：

```powershell
python "$HOME\.gemini\config\skills\anime-pipeline\scripts\pipeline_status.py" "<项目或系列目录>" --episode ep01
```

按状态或用户口令经 `sop_route.py` 路由到对应唯一步骤卡：

| 步骤 / 分叉 | 受管步骤卡（先跑索引） | 典型触发口令 | 关键输入 → 关键交付物 |
| :--- | :--- | :--- | :--- |
| **第一步** | [`anime-s1-script`](../anime-s1-script/CARD.md)（`s1.script`） | 「第一步」「原视频生剧本」「视频转剧本」「写/改少儿剧本」 | 原视频（或原创主题）→ `00_项目策划与设定总纲.md` + 分卷 + `完整合集_*总稿.md`（`audit_and_sync` 0 硬错） |
| **第二步** | [`anime-s2-character`](../anime-s2-character/CARD.md)（`s2.character`） | 「第二步」「角色生成」「单集建库」「补新角色和场景」 | 本集剧本 + 既有 `series.json` → 增量更新 `series.json` + 封板 `refs/`（角色/场景/联图/可选 `voice_ref`） |
| **第三步** | [`anime-s3-storyboard-jimeng`](../anime-s3-storyboard-jimeng/CARD.md)（`s3.storyboard`） | 「第三步」「剧本生分镜」「画故事板」「生成即梦提示词」 | 本集剧本 + `series.json` + `refs/` → `epNN/episode.json` + 纯灰 `storyboards/故事板_SXX.png` + `prompts/2_视频_SXX.txt` + 总控索引 |
| **第四步** | [`anime-s4-jimeng-to-h3`](../anime-s4-jimeng-to-h3/CARD.md)（`s4.h3.convert`） | 「第四步」「即梦转H3」「转H3提示词」「打包H3任务」 | `epNN/prompts/2_视频_SXX.txt` + `series.json` / `episode.json`（或零散素材）→ `epNN/h3_jobs/manifest.json` + 校验通过的 H3 提示词与核对单（**零 GPU**） |
| **第五步** | [`anime-s5-drive-upload`](../anime-s5-drive-upload/CARD.md)（`s5.h3.upload`） | 「第五步」「网盘上传」「上传网盘」「传到G盘」「同步到Google Drive」 | `epNN/h3_jobs/manifest.json` + `refs/` + 故事板 → `gdrive:ai_anime/<系列名>` 远端核验通过 + `epNN/h3_jobs/upload_receipt.json` + `epNN/网盘上传核对单.md`（**零 GPU**） |
| **第六步** | [`anime-s6-colab-video`](../anime-s6-colab-video/CARD.md)（`s6.h3.colab`） | 「第六步」「Colab生视频」「H3上云出片」「启动Colab跑H3」「跑manifest出片」 | `epNN/h3_jobs/manifest.json` + `upload_receipt.json` → `epNN/clips/*_h3.mp4` + `epNN/review/*_帧.jpg` + 24fps 拼接成片 + `log.md`（强制关机归零） |
| **分叉点 2** | [`anime-b2-jimeng-video`](../anime-b2-jimeng-video/CARD.md)（`b2.jimeng`） | 「分叉点2」「走即梦生视频」「即梦验片」「补拍替换」「拼合集」 | 第三步 `prompts/2_视频_SXX.txt` + 总控索引 → 即梦画布成片 `epNN/clips/*.mp4` → 抽帧质检 + 补拍替换 + 整集拼接 + `log.md` |
| **分叉点 3** | [`anime-b3-flow-video`](../anime-b3-flow-video/CARD.md)（`b3.flow`） | 「分叉点3」「动漫Flow出片」「走Flow生视频」「即梦转Omni」「anime-b3」 | 第三步 `episode.json` + `prompts/2_视频_SXX.txt` + `refs/` → `tools/flow_video_adapter` 隔离物化 `flow_video_job.json` → `flow-video-runner` 分波 720p（`≤10s` 折扣 + 0 积分 1080p）→ 硬切拼接 + `flash` 质检封板 |

---

## 三、统一工程目录契约（上下游无缝互通）
<!-- anchor: workspace_contract -->

一个完整动漫系列推荐采用“上游剧本目录 + 下游动画工程目录（`动画制作/`）”结构，也可直接从 `<SERIES>/` 独立启动：

```text
<项目根目录>/
├── 00_项目策划与设定总纲.md              # Step 1：项目圣经
├── 01_第一辑_EP01-EP05.md                # Step 1：分卷剧本
├── 完整合集_N集剧本总稿.md               # Step 1：audit_and_sync 无损重建总稿
├── source_analysis/                      # Step 1（可选）：原视频抽帧接触表、ASR 文稿与结构拆解单
└── 动画制作/                             # <SERIES> 根目录（Steps 2–6 & 分叉点 2 共用）
    ├── series.json                       # Step 2：单集增量维护的角色/群体/场景/scale_rule/style/dialogue
    ├── log.md                            # Step 6 / 分叉点 2：已拍剧集记录
    ├── prompts/                          # Step 2：角色与场景设定图提示词
    ├── refs/                             # Step 2：封板角色设定图、场景母图、多人物联图、可选 voices/*.wav
    └── epNN/
        ├── episode.json                  # Step 3：单集分段镜头、连戏锚点与对白音效
        ├── storyboards/                  # Step 3：纯黑白灰阶故事板 故事板_SXX.png（1376×768 PNG）
        ├── prompts/                      # Step 3：1_故事板_SXX.txt、2_视频_SXX.txt、合集.md
        ├── 即梦画布制作总控索引.md       # Step 3 → 分叉点 2 入口索引
        ├── AGY_H3交接清单.md             # Step 3 → Step 4 交接清单（check-handoff --target h3）
        ├── h3_jobs/                      # Step 4→5→6：h3_prompt_*.txt、comfyui_api_*.json、manifest.json、upload_receipt.json
        ├── H3任务核对单.md               # Step 4 交付核验摘要
        ├── 网盘上传核对单.md             # Step 5 交付的 Google Drive 校验报告与 Notebook 直填参数
        ├── clips/                        # Step 6 / 分叉点 2：回流成片（epNN_S01_h3.mp4 或即梦成片）
        ├── flow_ws/                      # 分叉点 3（可选独立目录）：flow_video_job.json、分段 720p/1080p 与封板清单（绝不覆写上游）
        └── review/                       # Step 6 / 分叉点 2 / 分叉点 3：抽帧拼图与视觉质检记录
```

---

## 四、跨端协作与全局铁律
<!-- anchor: redlines -->

1. **双端分工建议**：
   - **Codex（GPT）**：可直接承接前置 **第一步～第三步 + 分叉点 2 回流验片拼接**（通过 `anime-pipeline-codex-pack` 同步包落盘，零 Colab/H3/rclone 代码）；
   - **Antigravity（AGY）**：全 6 步 + 分叉点 2 完整可用，且**独占第四步（H3 转换封包）、第五步（Google Drive 网盘上传与远端校验）与第六步（Colab G4/H100 云端出片）**；第 2/3 步生图内置 **`codex` / `local` / `flow` 三选一前置确认**（`IMAGE_BACKEND=codex|local|flow`：`codex` 为 `codex_image_bridge` MCP 0 Gemini 生图额度，`local` 为 AGY 内置 `image-generator`，`flow` 为 `flow-image-runner` Google Flow Ultra 5x 0 积分 4x 纯 1K）。
2. **多模态看图隔离**：主窗口（Root）严禁连续打开多张本地图片（设定图/故事板/抽帧拼图/原视频接触表）；所有视觉分析与审图一律派发独立 **`flash` 子代理**（`Model: "flash"`，单批 `≤ 4–6` 张），结论落盘文本/JSON 后主窗口只读摘要。
3. **遇错即停与单集增量复用**：任意校验脚本（`audit_and_sync.py`、`asset_registry.py`、`storyboard_ops.py check-handoff`、`validate_h3_prompt`、`upload_to_gdrive.py`、`run_colab_cli.ps1`）返回非零退出码一律原地停机上报；跨集制作严禁重画 `series.json` 中已封板的老角色与老场景。
