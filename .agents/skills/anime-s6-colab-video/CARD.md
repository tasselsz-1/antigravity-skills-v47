# 第六步：Colab 生视频（`anime-s6-colab-video`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L14: `## 0. 绝对红线（算力、安全与防空烧）`
- L32: `## 1. 标准 3 步上云出片 SOP`

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **上下游边界**：本 Skill 是 `anime-pipeline` 的**第 6 步（分叉点 1 终点）**，严格消费第四步 `anime-s4-jimeng-to-h3` 已经硬校验通过的 `epNN/h3_jobs/manifest.json` 与第五步 `anime-s5-drive-upload` 上传核验落盘的 `epNN/h3_jobs/upload_receipt.json`。**本步默认不重写提示词**，只负责从 Google Drive 拉取已核验任务包到 Colab GPU 无损出片、强关机归零、回流抽帧质检并拼接交付。

---

## 0. 绝对红线（算力、安全与防空烧）
<!-- anchor: redlines -->

1. **先验收第四步 `manifest.json` 与第五步 `upload_receipt.json`，严禁空烧 GPU**：
   - 上云前必须确认 `epNN/h3_jobs/manifest.json` 已存在、所有选中段落 `missing_files == []`；
   - `run_colab_cli.ps1` 会先调用第五步 `upload_to_gdrive.py --check-receipt` 核对 `manifest_sha256` 与 `assets_fingerprint`：
     - **回执有效** → 自动沿用回执里的 `drive_series_dir`，**跳过重复上传**直接抢卡出片；
     - **未传或本地文件已更新** → 默认自动调用第五步 `upload_to_gdrive.py` 完成标准化上传与远端核验后再启 Colab（若传 `-RequireUploadReceipt` 则直接停机要求先走第五步）。
2. **默认无损档位与 CLI 自动抢卡策略（用户已锁定）**：
   - 正式出片默认 **`-Gpu G4`**（Colab **G4 96GB Blackwell** 性价比主力，自动与 **H100 80GB** 交替多轮重试，默认 `-AssignRounds 4` 共最多 16 次 POST，**严禁私自降级到 A100/L4/T4**；用户无 H200 权限，严禁默认选 H200）；
   - 默认无损画质由第四步锁入 `manifest.json`（`h200-max` 纯 BF16 + `768p` `1344×768` @ 24fps 满血 20 步 + 禁用全局 SageAttention 规避 `ComfyUI#15263` 噪点 Bug）；
   - 仅当全部多轮自动抢卡仍失败（或遇 400/412/鉴权硬错误）时，才停止并通知用户切换备选网页端 Notebook。
3. **强制闭环关机与凭据零泄露**：
   - 严禁查看或打印 `rclone.conf`、`colab_ed25519`、`HF_TOKEN`；严禁运行阻塞 TTY 的交互命令；
   - 无论成功或报错，`run_colab_cli.ps1` 的 `try/finally` 必须清理 `/tmp/rclone.conf`、`/tmp/.hf_token`，执行 `colab stop` 并跑 `colab sessions` + `colab usage` 核验 `Active assignments: 0`、`Usage rate: 0.00/hr`。遇非零退出码原地停机上报，严禁伪造通过。
4. **多模态看图隔离**：出片抽帧拼图后，主窗口严禁连续读取多张拼图；必须派发独立 **`flash` 审图子代理**（`Model: "flash"`，单批 `≤ 4–6` 张）做 6 项质检并输出纯文本报告。

---

## 1. 标准 3 步上云出片 SOP

### 第 1 步：启动本机全自动 Colab 调度（主通道 · 零 SSH 优先 + Detached 断线免疫）
<!-- anchor: colab_dispatch -->
```powershell
powershell -ExecutionPolicy Bypass -File "<WORKSPACE_ROOT>\.agents\skills\anime-s6-colab-video\scripts\run_colab_cli.ps1" `
  -SeriesLocalDir "<SERIES目录>" `
  -Episode "epNN" `
  -Gpu "G4"
```
常用可选参数：
- `-Transport zero-ssh|ssh`：默认 `zero-ssh`（经 `colab-av` Jupyter REST/WSS 零 SSH 直连 + 16MB 分片上传，无需 `colab_ed25519` 私钥、免 SSH 429 限流；遇代理异常可传 `-Transport ssh` 一键回退传统 `colab ssh`）；
- `-OnlyParts "S01,S02"`：仅跑指定段（如局部重抽或分批出片）；
- `-SkipExisting`：跳过 `epNN/clips/` 已存在的成片断点续跑；
- `-DriveSeriesDir "ai_anime/<自定义云端目录>"`：覆盖云端目录（未指定时优先复用第五步回执目录）；
- `-ForceUpload`：忽略已有有效回执，强制重跑第五步上传与远端核验；
- `-RequireUploadReceipt`：严格要求先独立跑完第五步，不自动补传；
- `-SkipUpload`：跳过上传核查，直接信任云端目录已有文件；
- `-SkipBuild`：兼容旧口令（本步默认即直接消费第四步 `manifest.json`，绝不覆盖第四步精修的 H3 提示词）；
- 若需从零预热权重到 `gdrive:models/minimax_h3`，使用低成本 CPU 预热脚本 [`scripts/precache_colab_cli.ps1`](./scripts/precache_colab_cli.ps1)。

> **备选通道（CLI 多轮抢卡全部耗尽时）**：第五步已将素材与任务包上传至 Google Drive 并在 `epNN/网盘上传核对单.md` 写好直填参数；直接在 Colab 网页端打开 [`resources/MiniMax_H3_Colab_H200.ipynb`](./resources/MiniMax_H3_Colab_H200.ipynb) 选 **G4**（或 H100），填入 `SERIES_DIR` / `EPISODE` 并保持 `USE_EXISTING_MANIFEST = True` 运行（详见 [`references/colab-h3-ops-and-qc.md`](./references/colab-h3-ops-and-qc.md)）。

### 第 2 步：确认关机归零 + 抽帧 6 项质检
1. 核查命令结束日志显示 **`Active assignments: 0`** 与 **`Usage rate: 0.00/hr`**，且成片已同步落盘至 `<SERIES>\epNN\clips\*_h3.mp4`。
2. `run_colab_cli.ps1` 默认会自动运行本 Skill 自带的 `scripts/review_clip.py` 生成 `epNN/review/*_帧.jpg`（若跳过可手动执行）。
3. 派发独立 **`flash` 审图子代理**按 [`references/colab-h3-ops-and-qc.md`](./references/colab-h3-ops-and-qc.md) 执行 6 项质检（无边框水印、角色锁死、4 格顺序节奏、口型表情、场景连贯、有效音轨）。
4. 若某段需微调重抽：回第四步改 `custom_h3_prompt_SXX.txt` 或换 `--seed` 重编 `manifest.json` → 经第五步刷新网盘（或直接让第六步自动触发第五步补传）→ 第六步加 `-OnlyParts "SXX"` 单段重跑。

### 第 3 步：24fps 原生拼接整集与归档
全部段落质检 PASS 后，用本 Skill 自带的 `compile.py` 按精确段序拼合成片（默认继承 H3 原生 24fps，无帧率抖动），并更新 `SERIES/log.md`：
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-s6-colab-video\scripts\compile.py" concat `
  "<SERIES>\epNN\EPNN_H3成片.mp4" `
  "<SERIES>\epNN\clips\epNN_S01_h3.mp4" "<SERIES>\epNN\clips\epNN_S02_h3.mp4" ...
```
向用户汇报：本地成片与 G 盘路径、视频参数（分辨率/帧率/时长/音轨）、质检结论与 Colab 剩余计算单元余额。
