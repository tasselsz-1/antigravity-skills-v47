# 分叉点 3：Google Flow Omni 分段出片与物理硬切封板（`anime-b3-flow-video`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- `## 0. 开工前必守的 6 条红线`
- `## 1. 拆段规划与解耦工作区物化（0 积分）`
- `## 2. Flow 分波 720p 出片、物理硬切拼接与独立 flash 质检`

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 `references/`；上下游步骤 Skill（如 `anime-s3-storyboard-jimeng`、`flow-video-runner`）下文只写名字、不给跨步相对链接，严禁跨步通读。交接只认磁盘契约与产物（`governance/contracts/anime-pipeline.yaml#s3_to_b3`、`governance/contracts/flow-video.yaml`、`flow_video_job.json`）。

> **位置与定位**：本 Skill 承接第三步 `anime-s3-storyboard-jimeng` 封板后的**分叉点 3（走 Google Flow `omni-1.2-flash` 分段出视频）**，与 **分叉点 1（Colab H3 `S4→S5→S6`）**、**分叉点 2（即梦/LibTV `B2`）** 同权并列；通过共享无侵入适配包 `tools/flow_video_adapter/` 与公开契约 `governance/contracts/flow-video.yaml` 解耦对接 `flow-video-runner` 执行引擎，完成「原即梦 18 槽位校验 → `≤10s` 物理硬切拆段与纯彩 6 图装配 → Flow 720p 分波出片 → 24fps/48kHz 硬切拼接 → 独立 `flash` 视觉质检 → 防篡改封板」全闭环。

---

## 0. 开工前必守的 6 条红线
<!-- anchor: redlines -->

1. **Flow 账号硬隔离（`MEM-0021`）**：生视频仅限 **1 号 `account_1`** 或 **2 号 `account_2`**，**严禁使用 3 号 `account_3`**（3 号积分少、专供 0 积分生图 `nano3`，24h 额度不足默认自动降档 `nano2`）；`tools/flow_video_adapter` 已内置硬拦截，传入 3 号直接报错。
2. **严禁传黑白四宫格故事板给 Omni**：纯灰 `2×2` 故事板仅作导演构图文字蓝图，**绝不作为参考图上传**；单段严格限制 **`≤ 6` 张纯彩参考图**（双端通吃 Flow 7 槽 / API 6 槽上限；保留 `storyboards/_refs/` 中的纯彩裁切图，自动剥离 `故事板_*.png`；三视图道具须先 0 成本裁切单视角图防复制）。
3. **`≤ 10s` 折扣优先 + 镜 2→3 强连贯不强制切分 + 新旧分轨**：
   - Flow 阶梯计费：**`1–10s` = `3 分/秒` + `1080p` 超分 `0` 分**，`11–15s` 超出部分 `6 分/秒` + 超分 `+1 分/秒`（15s 共 `65` 分）；
   - **既有 15s 旧项目（不改旧剧本/故事板结构防返工）**：优先按真实硬切边界拆为两段 `≤ 10s`（合计 `45` 分省 `31%`）：镜 2→3 可切时拆 **`8s + 7s`**；镜 2→3 连贯要求大时**绝不强拆 2→3**，优先在 **镜 3→4 拆 `10s + 5s`**；若全段强连贯无法自然落刀则保戏走单段 `15s`（`65` 分）；
   - **后续新项目立项**：优先原生 **`10s/段`**（2–3 镜，`30` 分含免费 1080p，免二次拆段），或需兼顾即梦 15s 四宫格时写词刻意把 `镜 2→3` 设为硬切边界。
4. **防“亚空间” + 尾帧局部接戏 + 左右手互斥锁（格式卡 V1.2 实证）**：
   - 相邻空间地标的运动镜必须锁死**低机位固定中景双地标同框**，严禁写紧跟空地特写平移造出纯地砖“亚空间”，且上镜放行不得越过下镜起点地标；
   - 拆段后下游镜头若只需呈现道具的**局部或结果态**（如车头深扎垃圾桶仅露尾翼），严禁继续传完整白底道具图，必须改传**上游定稿实拍尾帧**并显式禁借用特写机位；
   - 角色同时持有固定手部锚点道具与表演动作时，必须在提示词锁死左右手互斥分工。
5. **720p 先行定稿 + 遇错即停零重试**：统一走 `flow-video-runner` V2 单飞锁、共享热会话 `daemon` 与跨模态 `15m` 冷却，先 `720p` 原生出片并验片定稿，待冷却 `≥ 10 分钟` 后仅对留用 `≤ 10s` 段跑 **0 积分 `1080p` 超分**；任何 `403/429/#1010` 一律零自动重试。
6. **只读上游与多模态看图隔离（`ADR-0006`）**：所有适配产物（`flow_video_job.json`、`cuts.csv`、投喂总表、分段成片）必须落入独立 `<runner_workspace>`，**绝不原地覆写** `epNN/storyboards/`、`epNN/prompts/` 或旧版 H3/LibTV 成片；主窗口严禁直接看抽帧拼图，必须派独立 **`flash` 子代理**（`Model: "flash"`，单批 `≤ 4–6` 张，`SEMANTIC_MISMATCH` 一票否决）。

---

## 1. 拆段规划与解耦工作区物化（0 积分）
<!-- anchor: split_and_stage -->

本阶段 100% 离线、零积分、零改动上游原稿，统一调用解耦适配包 `tools/flow_video_adapter` 完成只读体检、拆段与工作区物化：

- **第 1 步｜只读体检原即梦提示词与彩图槽位（`inspect`）**：
  ```powershell
  python -B -m tools.flow_video_adapter inspect `
    --series-dir "<SERIES目录>" --episode epNN [--segments S01,S02]
  ```
  兼容新版 Seedance 2.5 18 槽位与旧版（如 EP01）即梦提示词；自动剥离纯灰四宫格故事板（保留 `storyboards/_refs/` 纯彩裁切图），并高亮 `AMBIGUOUS_SAME_CAMERA`（歧义“同机位”诱导连贯拉镜）、`OVER_6_COLOR_REFS`（纯彩图超 6 张）等高危项。
- **第 2 步｜生成 `≤ 10s` 折扣拆段方案（`split-plan`）**：
  ```powershell
  python -B -m tools.flow_video_adapter split-plan `
    --series-dir "<SERIES目录>" --episode epNN --split S01=3 --out "<FLOW_WS>\split_plan.json"
  ```
  `--split S01=3` 表示在 **镜 3 → 镜 4** 物理硬切（如 `10s + 5s = 45` 分，保护镜 2→3 连贯并省 `20` 分）；`--split S01=2` 表示在 **镜 2 → 镜 3** 拆 `8s + 7s`；`--split S01=0` 表示保戏不拆跑 `15s`；未手工指定时自动依据每镜描述识别硬切/连贯边界给出推荐切刀与积分对比表。
- **第 3 步｜按格式卡 V1.2 精修英文 Omni 提示词并物化隔离工作区（`stage-runner`）**：
  先精读本卡配套格式圣经 [`references/omni-format-card.md`](./references/omni-format-card.md)（V1.2 · 10 条红线 + 18 槽位 1:1 映射 + 模板 A/B + 12 项发车前自检），将待拍分段的英文 Omni 提示词逐段写定（可先由 `stage-runner` 输出骨架后再精修放入 `--prompts-dir`），再执行物化（落盘符合 `governance/contracts/flow-video.yaml` 的 `flow_video_job.json`、`cuts.csv` 与 `第三棒_视频推流投喂总表.json`）：
  ```powershell
  python -B -m tools.flow_video_adapter stage-runner `
    --series-dir "<SERIES目录>" --episode epNN `
    --out-dir "<FLOW_WS>" --profile account_2 `
    --split S01=3 [--prompts-dir "<已精修英文提示词目录>"]
  ```
  核验 `flow_video_job.json` 中 `flow_profile` 锁在 `account_1` / `account_2`、每段 `ref_count <= 6` 且 `0` 黑白故事板、`12` 项发车自检全绿。

---

## 2. Flow 分波 720p 出片、物理硬切拼接与独立 flash 质检
<!-- anchor: flow_run_and_qc -->

本阶段由共享执行器 `flow-video-runner` 承接浏览器与 WAF 限流节拍，出片后由 `tools/flow_video_adapter` 完成硬切拼接、抽帧与封板：

- **第 1 步｜交由共享执行器 `flow-video-runner` 分波出片**：
  按 `flow-video-runner` V2 规程对接 `<FLOW_WS>` 执行（严禁跳步或绕过单飞锁）：
  ```powershell
  $RUNNER = "<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_runner.py"
  $EP_CN  = "第02集"   # 与 stage-runner 输出的 episode_label 一致

  # 1) 零积分体检与干跑校验（确认 warnings=[] / errors=[]）
  python -B $RUNNER doctor --offline --profile account_2
  python -B $RUNNER plan   --project-root "<FLOW_WS>" --episode $EP_CN --profile account_2 --batch-size 2
  python -B $RUNNER run    --project-root "<FLOW_WS>" --episode $EP_CN --profile account_2 --dry-run

  # 2) 按需复用/启动同账号有界共享热 daemon，先跑 1 条冒烟再推进波次（720p 原生）
  python -B $RUNNER run    --project-root "<FLOW_WS>" --episode $EP_CN --profile account_2 --limit 1
  ```
  若 Part B 仅呈现道具局部/结果态，须先验通 Part A 并抽取其末镜尾帧替换 Part B `Image 5` 后再跑 Part B，绝不盲跑浪费积分。
- **第 2 步｜24fps/48kHz 物理硬切拼接与抽帧接触表**：
  ```powershell
  python -B -m tools.flow_video_adapter concat `
    --inputs "<FLOW_WS>\...\segment_01.mp4" "<FLOW_WS>\...\segment_02.mp4" `
    --out "<FLOW_WS>\EPNN_SXX_concat.mp4"

  python -B -m tools.flow_video_adapter extract-qc `
    --video "<FLOW_WS>\EPNN_SXX_concat.mp4" `
    --out "<FLOW_WS>\EPNN_SXX_qc_contact.jpg" --fps 1.0 --cols 4
  ```
- **第 3 步｜独立 `flash` 视觉质检、单半段补拍与封板归档**：
  1. 派独立 **`flash` 审图子代理**（`Model: "flash"`，单批 `≤ 4–6` 张，严禁 `inherit`）对照 `references/omni-format-card.md` 做 6 维 + 格式卡专项核验（无水印/乱码/素描边、身高阶梯与角色左右锚点锁死、硬切干脆无拉镜/无亚空间、道具单件零漂移、左右手不换手、口型与完整普通话台词无复读）；
  2. **局部返修最小代价原则**：若仅 Part A 或 Part B 之一有瑕，**只重修缺陷半段**（复用已 `PASS` 半段零重复扣分）；若某镜构图极复杂 R2V 仍漂移，转**路径 B 兜底**——裁出对应黑白故事板单格去角标，由 3 号 `account_3`（`nano3`→不足自动 `nano2`，0 积分）生 16:9 纯彩首帧后改走 `i2v`；
  3. **封板与可选 0 积分 1080p 超分**：用户确认 720p 定稿即可封板时，复制为 `*_SEALED_720p_*.mp4` 并由 `write_sealed_manifest` 落盘含 `SHA-256`、`media_id` 与质检结论的 `*_SEALED_MANIFEST.json`；若用户明确要求升原生 1080p，须在生视频冷却 `≥ 10 分钟` 后经 `flow_runner.py upscale --scale 1080p` 对 `≤ 10s` 定稿段 0 积分超分并重新拼接封板；全集收尾后更新 `SERIES/log.md`。
