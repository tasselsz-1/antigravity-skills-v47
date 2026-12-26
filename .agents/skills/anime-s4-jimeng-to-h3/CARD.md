# 第四步：即梦提示词转 H3 提示词与封包（`anime-s4-jimeng-to-h3`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L18: `## 0. 开工前必守的 5 条红线`
- L30: `## 1. 入口 A：标准工程一键无损转换与封包（接第三步 · 首选）`
- L48: `## 2. 入口 B：零散素材直喂转换与封包（不依赖第三步工程）`
- L67: `## 3. 第四步收口与交接第五步`


> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **上下游边界**：本 Skill 是 `anime-pipeline` 的**第 4 步（分叉点 1 首段）**，承接第三步 `anime-s3-storyboard-jimeng` 产出的即梦 18 槽位提示词与故事板，**纯本地完成 MiniMax-H3 提示词无损转换、多维度硬校验与 `manifest.json` 封包**。
> **绝不在此步启动 Colab 或上传网盘**；全部核验绿灯后先进入第五步 `anime-s5-drive-upload` 将素材与任务包上传至 Google Drive，再进入第六步 `anime-s6-colab-video` 上云出片。

---

## 0. 开工前必守的 5 条红线
<!-- anchor: redlines -->

1. **零 GPU 消耗隔离**：本步严禁执行 `colab new` / `run_colab_cli.ps1`；只做提示词转换、`validate_h3_prompt` 硬校验与 `epNN/h3_jobs/manifest.json` + `comfyui_api_*.json` 打包。
2. **原生时长与素材硬上限**：
   - MiniMax-H3 (`ref2va`) 原生训练上限为 **15 秒**（362 帧 @ 24fps，`17k+5` 网格；推荐 4 格 12–15 秒）。遇 30 秒单段即梦工程，必须先拆段为多个 10–15 秒段，禁止强行截断。
   - 单段参考图严格 **`≤ 9` 张**（`<Picture 1>` ~ `<Picture 9>`），参考音频严格 **`≤ 3` 段**（`<Audio 1>` ~ `<Audio 3>`）。
3. **零 `@图N` 残留、零编号越界与三层中英双语禁字幕红线**：所有 `@图1`、`@图片1`、`图1`、`@音频1` 必须 100% 精准替换为与资产排位一致的 `<Picture N>` / `<Audio M>`；故事板默认排最后（`<Picture N>`），并强制写入网格阅读顺序、**严禁渲染分镜黑框/白边/宫格分割线/镜头序号**，以及**开头置顶 + 逐句对白标记 + 结尾全局中英双语绝对禁字幕条款**（`no subtitles, no captions, no burned-in text, clean textless footage`），且正文中避免堆砌具象负面家具名词引发反向词泄露。
4. **保真继承第三步连续性锚点**：完整保留第三步锁死的 `空间`、`道具连续`、`角色状态`、`比例与景别`、`上一段交接`、`结束状态`、`灯光／氛围` 与对白音效，详见 [`references/h3-prompt-conversion.md`](./references/h3-prompt-conversion.md)。
5. **默认无损规格锁定**：打包默认 `--profile h200-max`（纯 BF16 `ref2va_pruned_bf16` + BF16 `Qwen3-VL-32B` + FP16 Video VAE + FP32 Audio VAE，`ref_image_size=max`）+ `--resolution 768p`（16:9 为 `1344×768` @ 24fps，满血 20 步）；仅在用户明确要求极速试节奏时才传 `--resolution 480p --turbo` 或 `--profile h200-fast`。

---

## 1. 入口 A：标准工程一键无损转换与封包（接第三步 · 首选）
<!-- anchor: pack_h3_jobs -->

1. **自动从即梦 `2_视频_SXX.txt` + `series.json` + `episode.json` 转换并打包**：
   ```powershell
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s4-jimeng-to-h3\scripts\jimeng_to_h3.py" `
     "<SERIES目录>" epNN `
     --profile h200-max --resolution 768p --strict-gray
   ```
   自动完成：解析 `2_视频_SXX.txt` → 对齐 `<Picture 1..N>` 与可选 `<Audio 1..M>` → 生成可编辑 `epNN/h3_jobs/custom_h3_prompt_SXX.txt` 与 `h3_prompt_SXX.txt` → 硬校验（0 `@图N`、0 越界、全素材存在、时长 ≤15s、纯灰故事板）→ 生成 `comfyui_api_SXX.json`、`manifest.json` 与 `epNN/H3任务核对单.md`。
2. **人工/模型精修口型与节奏后重编译**：
   编辑 `epNN/h3_jobs/custom_h3_prompt_SXX.txt` 后，加 `--keep-custom` 重打包（保留手改稿并重跑硬校验）：
   ```powershell
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s4-jimeng-to-h3\scripts\jimeng_to_h3.py" `
     "<SERIES目录>" epNN --profile h200-max --resolution 768p --keep-custom --strict-gray
   ```

---

## 2. 入口 B：零散素材直喂转换与封包（不依赖第三步工程）

当用户只给一段零散即梦提示词 + 几张本地角色图 + 1 张故事板时：
1. 按 [`references/h3-prompt-conversion.md`](./references/h3-prompt-conversion.md) 改写为 MiniMax-H3 五段式提示词存至 `<工程目录>\ep01\h3_prompt_src.txt`；
2. 运行直喂打包器生成同构 `manifest.json`：
   ```powershell
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s4-jimeng-to-h3\scripts\pack_direct_job.py" `
     --out-dir "<WORKSPACE_ROOT>\h3_projects\<项目名>" `
     --episode ep01 `
     --prompt-file "<WORKSPACE_ROOT>\h3_projects\<项目名>\ep01\h3_prompt_src.txt" `
     --ref "角色A=<角色A图片路径>" `
     --ref "角色B=<角色B图片路径>" `
     --storyboard "<4格故事板路径>" `
     --duration 12 --ratio 16:9 --resolution 768p --profile h200-max
   ```
   多段传 `--multi-part --part A` 与 `--multi-part --part B --append`；可选 `--audio "角色A=<干声.wav>"`、`--board-first`、`--seed`、`--turbo`。

---

## 3. 第四步收口与交接第五步

向用户展示核对摘要（`<Picture 1..N>` / `<Audio 1..M>` 映射表、每段帧数/秒数/分辨率/档位、`missing_files == 0`、`H3任务核对单.md` 与 `manifest.json` 路径）：
- 若用户要求“转完直接上传网盘/上云出片”，立即衔接第五步上传 Google Drive，再进第六步 Colab 出片；
- 否则等用户过目确认后触发第五步：**`anime-s5-drive-upload`**（「第五步：将 `<SERIES目录>` `epNN` 的素材与 `manifest.json` 上传至 Google Drive 并做远端核验」），随后再进第六步 **`anime-s6-colab-video`**。
