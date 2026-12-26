# 第二步：角色生成与单集增量资产建库（`anime-s2-character`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L16: `## 0. 开工前必守的 5 条红线`
- L33: `## 1. 标准执行 SOP`
- L80: `## 2. 第二步收口与交接第三步`



> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **上下游边界**：本 Skill 是 `anime-pipeline` 的**第 2 步**，承接第一步 `anime-s1-script` 输出的剧本角色/场景清单，完成本集所需视觉与可选音色资产封板；完成后进入第三步 `anime-s3-storyboard-jimeng` 生成纯黑白故事板与即梦 18 槽位提示词。

---

## 0. 开工前必守的 5 条红线
<!-- anchor: redlines -->

1. **单集增量建库（Reuse-or-Create）铁律**：
   - **首次立项（EP01）**：只需为本集出场角色与场景建库写入 `SERIES/series.json` 并落盘 `SERIES/refs/`，无需一口气画完全季 15 集未出场资产。
   - **后续集数（EP02+）**：先跑 `asset_registry.py plan` 对账！**凡已在 `series.json` 登记且 `refs/` 文件存在的老角色、老场景、老音色，一律 100% 锁死复用，严禁重画覆盖**；仅对本集新增角色/新场景/新组合联图增量追加进 `series.json` 并出图。
2. **生图后端三选一前置确认（强制硬闸门）**：
   - 进入任何设定图/场景图生成前，若用户本轮未明说后端，**必须先调用 `ask_question` 让用户三选一**（`IMAGE_BACKEND=codex|local|flow`）：
     - **`codex`（推荐，0 Gemini 生图额度）**：通过 `codex_image_bridge` MCP 驱动本机桌面端 Codex，1 张设定图 = 1 个全新隔离进程，支持单张 `resume_edit_instruction` 原地精修；
     - **`local`（AGY 本地）**：调用内置 `image-generator` 子代理，严守外层禁读图与单次生成硬锁（`≤ 2` 路并发，禁子代理自检重绘）；
     - **`flow`（Google Flow 0 积分）**：调用 `<WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\flow_image_runner.py --adapter anime-prompts`，Ultra 5x **0 积分**、默认 `4x`（2×2 选优）**纯 1K 原生交付**、真 PNG 落盘、单波热会话 Chrome + Start-to-Start 节拍、满 100 tiles 自动 Project 轮换、日 80 次主动大休、双池 `auto` 路由（`hero` 设定/场景母图保 `nano-pro` 500/日）、Playwright + 全局单飞锁 + 合并 10m `≤ 8`（非高峰弹性 `10`/高峰恢复 `6`）token + 零自动重试。
   - 详见 [`references/03-image-backend-and-qc.md`](./references/03-image-backend-and-qc.md)。
3. **原创与多元美学红线**：只做 100% 原创角色（禁用真人、明星与既有动漫角色）；拒绝“瓜子脸 + 磨皮”网红均值脸，突出剪影差、身高胖瘦阶梯、主色分离与鲜活神态（可按需联动 `image-style-reference` S001–S108 锁定画风）。
4. **场景居住感与物理尺度锁死**：场景母图严禁画成空荡无人的毛坯大展厅，必须保持温馨真实生活密度 + 表演区与锚点区生态位分离 + 零文字水印，并在 `series.json` 写死 `scale_rule`（角色真实身高与桌台/门框物理参照比）。
5. **多模态看图隔离与最多补救 1 次**：主窗口严禁连续打开设定图；每批设定图落盘后必须派发独立 **`flash` 视觉子代理**（`Model: "flash"`，单批 `≤ 4–6` 张原图）核查三视图一致性、配饰左右方位、多手多脚、零乱码水印与家具真实尺度；单张问题图最多自动补救 1 次，仍未过交用户裁决。

---

## 1. 标准执行 SOP

### 第 1 步：环境检查与工程初始化（首次或开新集）
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-s2-character\scripts\setup_check.py" "<SERIES目录>" epNN
```
检查 Python / ffmpeg / Pillow，初始化 `SERIES/refs/`、`SERIES/prompts/`、`SERIES/log.md`、`series.json`（已存在则不覆盖）与 `epNN/` 子目录。

### 第 2 步：单集资产复用盘点（EP01 建库 / EP02+ 增量查缺）
从本集剧本提取出场的角色 ID、群体 ID、场景 ID，先跑增量盘点脚本：
```powershell
# 查看当前库里已封板的全部可复用资产
python "<WORKSPACE_ROOT>\.agents\skills\anime-s2-character\scripts\asset_registry.py" audit "<SERIES目录>"

# 按本集出场名单对比：列出哪些直接复用、哪些缺图、哪些是全新新增
python "<WORKSPACE_ROOT>\.agents\skills\anime-s2-character\scripts\asset_registry.py" plan "<SERIES目录>" `
  --chars "hero_a,doudou,new_char" `
  --scenes "living_room,new_garden"
```
- `REUSE` 列表：直接锁死复用，不生成提示词、不重画。
- `CREATE_NEW` 列表：按 [`references/01-characters-and-anchors.md`](./references/01-characters-and-anchors.md) 与 [`references/02-scenes-and-scale-rule.md`](./references/02-scenes-and-scale-rule.md) 补全外形物理锚点（眼镜/护目镜状态、头饰鞋袜、包袋斜挎方向 `\` vs `/`、标志道具惯用手、详版 `look` + 视频精简版 `brief`），**增量追加**进 `series.json`（保留旧条目零改动！），确认 `scale_rule`、`style`、`video_style_brief`、`dialogue`、`ratio` 完整。

### 第 3 步：只为缺口/新增资产生成设定图提示词
```powershell
# 默认仅输出 refs/ 中尚不存在的设定图与场景图提示词（保护已封板老资产）
python "<WORKSPACE_ROOT>\.agents\skills\anime-s2-character\scripts\make_sheet_prompts.py" "<SERIES目录>" --only-missing
```
也可传 `--ids id1,id2` 定向输出指定新角色或新场景提示词。

### 第 4 步：三选一生图后端并生成封板资产
<!-- anchor: image_backend -->
1. 若本轮尚未确认后端，立即调用 `ask_question` 让用户选择 `codex`、`local` 或 `flow`（`IMAGE_BACKEND=codex|local|flow`，详见 [`references/03-image-backend-and-qc.md`](./references/03-image-backend-and-qc.md)）。
2. 生成以下本集缺口资产并归位至 `SERIES/refs/`（文件名与 `series.json` 的 `ref` 100% 一致）：
   - **新角色三视图/表情/动作设定图**（纯白无底，16:9 或 1:1；若宽图宽高比超 `0.4–2.5` 用 `scripts/grid.py rewrap 图.png --parts 4 --rows 2` 改排两行）；
   - **新常驻场景母图**（无角色、温馨生活密度、生态位分离、零文字）；
   - **本集所需多人物身高比例联图**（`refs/多人物合一_<组合名>.png`，纯白无底，按真实身高与胖瘦阶梯同框排齐，供第三步多人故事板双垫图）；
   - **（可选）新角色声线母本 `voice_ref`**（如计划走第四/五/六步 H3 音色克隆：若从参考视频/音频提纯干声，可直接零 SSH 运行 `colab-av --json separate "<素材路径>" -o "<临时目录>" --gpu T4` 提取 `.vocals.wav` 并裁 8–12s 清晰干声落盘 `refs/voices/<角色id>.wav`；若无参考素材则按 `voice-dubbing-studio` 规范用 Colab 云端 VoxCPM 2 捏制，并写入 `series.json` 对应角色的 `voice_ref` 字段；单段最多引用 3 段音频；**默认严禁调用本机 GPU / 本地声音复刻模型**，本地模型精度不足，除非用户当轮明确要求走本地）。

### 第 5 步：独立 `flash` 视觉质检 + 硬校验封板
1. 派发独立 `flash` 子代理（每次 `≤ 4–6` 张原图）逐张核验新增设定图与场景母图，把质检记录写入 `SERIES/refs/资产质检记录.md`（或 `epNN/review/`）。
2. 运行硬校验脚本确认全部引用真实存在且图片头有效：
   ```powershell
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s2-character\scripts\asset_registry.py" verify "<SERIES目录>" --target h3
   ```
   （若仅走即梦不走 H3，可传 `--target jimeng`。）

---

## 2. 第二步收口与交接第三步

向用户汇报：
- 本集复用资产数 vs 新增封板资产列表（含可点击 `file:///` 路径）；
- `asset_registry.py verify` 与 `flash` 视觉质检结论；
- 引导进入第三步：**`anime-s3-storyboard-jimeng`**（「第三步：按本集剧本与封板资产生成 `epNN` 纯黑白故事板与即梦 18 槽位提示词」）。
