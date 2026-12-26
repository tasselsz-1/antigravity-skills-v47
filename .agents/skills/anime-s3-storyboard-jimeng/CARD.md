# 第三步：剧本生分镜板和即梦提示词（`anime-s3-storyboard-jimeng`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L19: `## 0. 开工前必守的 6 条铁律`
- L36: `## 1. 标准执行 SOP`
- L93: `## 2. 改单个情节（单格返修快捷入口）`
- L102: `## 3. 第三步收口与双分叉指引`



> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **上下游边界**：本 Skill 是 `anime-pipeline` 的**第 3 步**，承接 `anime-s1-script`（剧本）与 `anime-s2-character`（`series.json` + `refs/`）。本步封板后进入**全流程视频三分叉点**：
> - **分叉点 1（走 MiniMax-H3 + Colab）** → 进入第四步 `anime-s4-jimeng-to-h3`（要求每段严格 **10–15 秒**）
> - **分叉点 2（走即梦 Seedance 画布）** → 进入 `anime-b2-jimeng-video`（支持每段 ≤ 30 秒）
> - **分叉点 3（走 Google Flow Omni 分段出片）** → 进入 `anime-b3-flow-video`（经 `tools/flow_video_adapter` 解耦对接 `flow-video-runner`，优先 `≤10s` 折扣拆段与纯彩 `≤6` 图）

---

## 0. 开工前必守的 6 条铁律
<!-- anchor: redlines -->

1. **先锁目标视频路线与单段时长上限**：
   - 后续计划走 **H3 + Google Drive + Colab（第四/五/六步）** 或 **双路线通吃**：每段严格控制在 **10–15 秒**（推荐 4 格 `2×2`，每格 2.5–4 秒），严禁做 30 秒单段！
   - 明确**只走即梦画布（分叉点 2）**：允许单段最多 30 秒（9 格 `3×3`），每格 ≥ 2 秒。
2. **生图后端三选一前置确认（强制硬闸门）**：
   - 开始绘制故事板或单帧重绘前，若用户本轮未指定后端，**必须先调用 `ask_question` 三选一**（`IMAGE_BACKEND=codex|local|flow`）：`codex`（`codex_image_bridge` MCP 独立隔离进程，0 Gemini 生图额度，支持单格 `resume` 微调）、`local`（AGY 本地 `image-generator` 禁读图单次调用 + `≤ 2` 并发）或 `flow`（`flow_image_runner.py --adapter anime-prompts`，Ultra 5x 0 积分、`4x` 2×2 选优纯 1K、自动剥离 `CUT` 行、挂 `episode.json` 参考图与自动 `to-gray` 纯灰转换）；详细规程见 [`../anime-s2-character/references/03-image-backend-and-qc.md`](../anime-s2-character/references/03-image-backend-and-qc.md)（共享参考，门禁放行）。
3. **100% 纯黑白灰阶 + 仅数字角标**：所有故事板落盘为 `.png`（推荐 `1376×768`，4px 黑色十字分割线）并经 `storyboard_ops.py to-gray` 锁死 `R=G=B` 纯灰度；仅留左上角阿拉伯数字 `1–N`，绝无中英文字幕/气泡/拟声词/水印；英文 Prompt 禁止将全大写 `ZERO` 紧贴物体书写。
4. **严格遵守 17 条实拍防穿帮铁律**（详见 [`references/03-storyboard-pitfalls-17.md`](./references/03-storyboard-pitfalls-17.md)）：
   - 局部特写/中近景先用 `storyboard_ops.py crop-scene` 从封板场景母图按真实左右方位裁切局部参考图，严禁 180° 轴线家具镜像或特写硬塞整屋全景；
   - 远景/全景用温馨原版场景母图 + `storyboard_ops.py scale-cast` 预缩小人物联图（30%–35% 画高，中景 55%）双垫图，只缩人物不拉空房间；
   - 核验人物物理比例、交互朝向、道具 0 换手与真手五指解剖。
5. **原尺寸质检与单帧无损修复**：主窗口严禁打开故事板；派发独立 **`flash` 视觉子代理**逐格原尺寸高清核验（严禁用缩略总览替代）。仅 1 格有瑕时，单出 16:9 高清单帧质检 PASS 后，用 `storyboard_ops.py patch` 无损替换该象限并锁灰度；每图最多自动补救 1 次。
6. **图文 100% 零冲突对齐**：故事板全部 PASS 后，必须先对照定稿故事板视觉事实回填校准 `episode.json` 每格 `desc`，再重跑 `make_prompts.py` 刷新最终提示词。

---

## 1. 标准执行 SOP

### 第 1 步：确定分段分镜表并落盘 `epNN/episode.json`
1. 对照第一步剧本与 [`references/01-script-to-episode-json.md`](./references/01-script-to-episode-json.md) 写出本集分镜表给用户确认（核查全集景别张弛，避免连续多格贴脸大头连切；**少儿有声剧须同步复核：各关键操作/选项图卡格是否都有台词口头说清、不留让孩子看不懂的无声空档，且全集台词/花字 0 争议词**）。
2. 用户点头后写入 `SERIES/epNN/episode.json`（格式见 [`templates/episode.json`](./templates/episode.json)）：
   - 顶层写死全集锚点：`space_rule`、`prop_continuity`、`state_label`、`state_rule`、`forbidden`；
   - 每段 `parts[]` 写清 `id`（如 `S01`）、`title`、`duration`、`cast`、`groups`、`scene`、`scene_ref`（或 `scene_refs`）、`prev_handoff`、`end_state`、`lines`、`sfx_summary`、`shots[]`（每格含 `dur`、`desc`、`lighting`；如准备走 H3，可顺手给每格附精简 `dialogue`/`sfx`）。

### 第 2 步：首轮生成故事板提示词与垫图准备
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\make_prompts.py" "<SERIES目录>" epNN
```
按需使用 `storyboard_ops.py` 制备零漂移垫图：
```powershell
# 局部特写先按真实左右方位裁切场景母图（x0,y0,x1,y1 为 0~1 比例坐标）
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\storyboard_ops.py" crop-scene `
  --src "<SERIES>\refs\场景_阳台.png" --out "<SERIES>\epNN\storyboards\_refs\局部_洗手台.png" --box 0.45,0.15,1.0,0.95

# 远景/全景预缩小纯白底人物联图至画高 33%（防人物在温馨房间里膨胀变巨人）
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\storyboard_ops.py" scale-cast `
  --src "<SERIES>\refs\多人物合一_铁三角.png" --out "<SERIES>\epNN\storyboards\_refs\小比例_铁三角33.png" --ratio 0.33
```

### 第 3 步：生成纯黑白灰阶故事板 + 质检与单帧精修
1. 确认生图后端（`codex`、`local` 或 `flow`；若选 `flow`，用 `flow_image_runner.py --adapter anime-prompts` 自动剥离 `CUT` 行、挂 `episode.json` 参考图、`4x` 2×2 选优纯 1K 并自动 `to-gray` 纯灰转换），按段生成 4 格/单帧并落盘至 `epNN/storyboards/故事板_SXX.png`（单段集为 `epNN/storyboards/故事板.png` 或 `epNN/故事板.png`）。
2. 确定性拼图、单格无损替换与纯灰锁死：
   ```powershell
   # 4 张独立单帧拼成 1376x768 纯灰四宫格（4px 黑线 + 左上角数字）
   python "...\storyboard_ops.py" assemble --out "<SERIES>\epNN\storyboards\故事板_S01.png" --panels p1.png p2.png p3.png p4.png

   # 仅替换第 2 格（保留 1/3/4 格原像素）
   python "...\storyboard_ops.py" patch --board "<SERIES>\epNN\storyboards\故事板_S01.png" --panel 2 --src new_p2.png

   # 锁死并核查纯灰度 R=G=B
   python "...\storyboard_ops.py" to-gray "<SERIES>\epNN\storyboards\故事板_S01.png"
   python "...\storyboard_ops.py" check-gray "<SERIES>\epNN\storyboards\故事板_S01.png"
   ```
3. 派发独立 `flash` 子代理逐格原尺寸审核，将全部 PASS 记录写入 `epNN/review/故事板视觉质检记录.md`。

### 第 4 步：图文对齐终刷新（生成即梦 18 槽位视频提示词）
核对 `episode.json` 每格 `desc` 与定稿故事板 100% 吻合后，重跑 `make_prompts.py` 刷新全套交付文本（详见 [`references/02-jimeng-18slot-prompts.md`](./references/02-jimeng-18slot-prompts.md)）：
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\make_prompts.py" "<SERIES目录>" epNN
```
产出：`epNN/prompts/1_故事板_SXX.txt`、`epNN/prompts/2_视频_SXX.txt`（18 槽位全选即粘）、`epNN/prompts/00_EPNN全N段即梦视频提示词合集.md`、`epNN/即梦画布制作总控索引.md`。

### 第 5 步：静态封板硬校验与双分叉交接
<!-- anchor: static_seal -->
```powershell
# 若走分叉点 1（H3 + Colab）：校验每段 10–15s、纯灰 PNG、图≤9、音色≤3、图文一致并写交接单
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\storyboard_ops.py" check-handoff "<SERIES目录>" epNN --target h3 --write-handoff

# 若走分叉点 2（即梦画布）：校验 ≤30s、纯灰 PNG、图≤9 与交付文本一致
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\storyboard_ops.py" check-handoff "<SERIES目录>" epNN --target jimeng
```

---

## 2. 改单个情节（单格返修快捷入口）

```powershell
python "...\make_prompts.py" "<SERIES目录>" epNN panel 3 --part S04
python "...\make_prompts.py" "<SERIES目录>" epNN patch 2-3 --part S04
```

---

## 3. 第三步收口与三分叉指引

- **分叉点 1 → 第四步 `anime-s4-jimeng-to-h3`**：将刚产出的即梦 18 槽位提示词无损转换为 MiniMax-H3 `<Picture N>` / `<Audio M>` 专用提示词并硬校验打包 `manifest.json` → 经第五步 `anime-s5-drive-upload` 上传 Google Drive 并核验 → 第六步 `anime-s6-colab-video` Colab 出片。
- **分叉点 2 → `anime-b2-jimeng-video`**：直接带 `epNN/即梦画布制作总控索引.md` 与 `prompts/2_视频_SXX.txt` 上即梦画布生成 480p→超清视频，并回流抽帧验收与拼接。
- **分叉点 3 → `anime-b3-flow-video`**：通过解耦适配包 `tools/flow_video_adapter` 按格式卡 V1.2 将 `prompts/2_视频_SXX.txt` 转译为 `≤10s` 物理硬切分段与纯彩 `≤6` 图（自动剥离黑白四宫格），落盘独立 `flow_video_job.json` 交由 `flow-video-runner` 分波 720p 出片、物理拼接与独立 `flash` 质检封板（**新立项优先 `10s/段` 或写词刻意断开 `镜2→镜3` 连续；旧项目不改结构防返工**）。
