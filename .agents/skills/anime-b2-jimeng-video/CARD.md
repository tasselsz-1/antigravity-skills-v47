# 分叉点 2：即梦画布生视频与回流验收拼接（`anime-b2-jimeng-video`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L15: `## 0. 开工前必守的 4 条红线`
- L24: `## 1. 标准 4 步执行 SOP`



> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **位置与定位**：本 Skill 承接第三步 `anime-s3-storyboard-jimeng` 封板后的**分叉点 2（走即梦 Seedance 画布出视频）**；不调用第四步 H3、第五步网盘上传与第六步 Colab，直接完成“即梦出片 → 抽帧质检 → 局部补拍替换 → 全集拼接 → 更新 `log.md`”完整闭环（回流质检与拼接标准与第六步 H3 路线保持一致）。

---

## 0. 开工前必守的 4 条红线
<!-- anchor: redlines -->

1. **先 480p 抽卡验全片，全部满意再超清**：严禁直接开高清/超清盲抽，省额度优先。
2. **严格按 `@图1..N` 顺序框选节点**：故事板永远排最后；若画布实际上传顺序变化，必须同步微调提示词第 3 行的 `@图` 编号再点击生成。
3. **纯净粘贴零废话**：给用户复制的 `epNN/prompts/2_视频_SXX.txt` 自第一行起就是完整本体，打开即可全选粘贴，不额外夹带说明头或分隔线。
4. **看图隔离**：回流验片时主窗口严禁连续打开多张抽帧拼图；必须先跑 `review_clip.py`，再派独立 **`flash` 视觉子代理**（`Model: "flash"`，单批 `≤ 4–6` 张）逐项做 6 维质检并输出文本结论。

---

## 1. 标准 4 步执行 SOP

### 第 1 步：出片前快速核验
确认第三步已通过静态校验且全部即梦提示词齐备：
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-s3-storyboard-jimeng\scripts\storyboard_ops.py" check-handoff "<SERIES目录>" epNN --target jimeng
```
确认 `epNN/即梦画布制作总控索引.md`、`epNN/prompts/2_视频_SXX.txt`（单段为 `2_视频.txt`）与单段参考图 `≤ 9` 张全部就绪。

### 第 2 步：即梦 / Dreamina 画布出视频
详细操作见 [`references/jimeng-canvas-sop.md`](./references/jimeng-canvas-sop.md)：
1. 打开 `epNN/即梦画布制作总控索引.md`，将常驻角色设定图与场景母图保留为画布节点。
2. 逐段按 `2_视频_SXX.txt` 第 3 行的 `@图1` → `@图N` 顺序框选节点 → **视频生成 → Seedance 2.0 / 2.5 → 全能参考**。
3. 画幅选 `16:9`（按 `series.json`）、时长按第一行标题（15 秒或 30 秒）、清晰度先选 **`480p`** → 全选复制 `2_视频_SXX.txt` 粘贴生成。
4. 下载验片并放进 `SERIES/epNN/clips/`（建议按段号有序命名，如 `S01.mp4`、`S02.mp4`…）。

### 第 3 步：抽帧拼图与独立 `flash` 6 项视觉质检
<!-- anchor: clip_qc -->
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-b2-jimeng-video\scripts\review_clip.py" "<SERIES目录>" epNN
```
- 在 `epNN/review/` 生成 `<视频名>_帧.jpg`（每 0.5 秒 1 帧）并打印时长、分辨率、音轨与镜头切换点统计。
- 派发独立 **`flash` 审图子代理**对照 `2_视频_SXX.txt` 与 [`references/clip-qc-and-delivery.md`](./references/clip-qc-and-delivery.md) 做 6 项质检（无素描边框/水印/乱码、角色与配饰锁死、故事板镜头数与节奏吻合、口型自然、场景/道具连戏、有效音轨）。

### 第 4 步：局部补拍替换 / 全集拼接与归档
- **若仅中间 1–2 格有瑕且前后是硬切**：
  1. 用第三步 `make_prompts.py "<SERIES目录>" epNN patch 2-3 --part S04` 生成补拍提示词，在即梦单出该小段；
  2. 用 `compile.py replace` 无损按秒数替换：
     ```powershell
     python "<WORKSPACE_ROOT>\.agents\skills\anime-b2-jimeng-video\scripts\compile.py" replace `
       "<SERIES>\epNN\clips\S04.mp4" 3.5 11.0 "<SERIES>\epNN\clips\S04_patch.mp4" "<SERIES>\epNN\clips\S04_fixed.mp4"
     ```
- **全部段落 480p 核验满意并超清回流后，拼接整集**：
  ```powershell
  python "<WORKSPACE_ROOT>\.agents\skills\anime-b2-jimeng-video\scripts\compile.py" concat `
    "<SERIES>\epNN\EPNN_成片.mp4" `
    "<SERIES>\epNN\clips\S01.mp4" "<SERIES>\epNN\clips\S02.mp4" ...
  ```
  （默认保持首段原生帧率；如需统一指定帧率可传 `--fps 24` 或 `--fps 30`；合集多集拼接可加 `--titles "第1集 ..." "第2集 ..."`。）
- **更新 `SERIES/log.md`**：记录本集名字、地点、目标、招牌能力与结尾笑点，防后续集数撞梗；如需开拍下一集，直接回到第一步或第二步做增量复用。
