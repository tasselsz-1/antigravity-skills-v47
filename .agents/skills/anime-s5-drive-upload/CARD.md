# 第五步：网盘上传到 Google Drive（`anime-s5-drive-upload`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L16: `## 0. 开工前必守的 4 条红线`
- L30: `## 1. 标准上传与校验 SOP`
- L55: `## 2. 第五步收口与交接第六步`

> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **上下游边界**：本 Skill 是 `anime-pipeline` 的**第 5 步（分叉点 1 中段）**，承接第四步 `anime-s4-jimeng-to-h3` 校验封板的 `epNN/h3_jobs/manifest.json`，负责将全部本地素材与 H3 任务单安全同步到 **Google Drive (`gdrive:`)** 并执行远端完整性硬校验，交付回执后交由第六步 `anime-s6-colab-video`（CLI 自动调度或 Colab 网页 Notebook）拉取生视频。
> **本步零 GPU 消耗**：绝不启动 Colab，不烧任何计算单元。

---

## 0. 开工前必守的 4 条红线
<!-- anchor: redlines -->

1. **先验第四步本地任务包，绝不上传残次工程**：
   - 上传前必须确认 `epNN/h3_jobs/manifest.json` 存在、所有待传段落 `missing_files == []`，且每一张 `ref_images`、每一段 `ref_audios`、每一份 `comfyui_api_*.json` 与 `h3_prompt_*.txt` 均本地存在且非空；未达标一律原地停机回第四步补齐。
2. **凭据零泄露**：
   - 使用本机已固化的 `rclone`（`%USERPROFILE%\.local\bin\rclone.exe`）与配置（`%USERPROFILE%\AppData\Roaming\rclone\rclone.conf`，remote `gdrive:`）；
   - **严禁读取、打印或回显 `rclone.conf` 原文、token 或任何密钥**。
3. **上传后必须做远端逐项核验**：
   - 仅当远端 `rclone lsjson` 核验到 `manifest.json` 及所引用全部关键资产在 `gdrive:` 上**真实存在且字节大小 100% 一致**时，才允许写出 `status: "ok"` 的 `epNN/h3_jobs/upload_receipt.json`；任何缺漏或校验异常必须返回非零退出码并停机上报。
4. **防陈旧回执（SHA256 指纹锁）**：
   - 回执中记录 `manifest.json` 与全部引用资产的 SHA256 哈希；若后续回到第四步修改了提示词/重编了 `manifest.json` 或替换了故事板/参考图，必须重新运行第五步增量上传刷新回执，第六步也会自动比对指纹防误用旧云端包。

---

## 1. 标准上传与校验 SOP

### 方式 A：标准整工程增量上传（推荐 · 默认排除旧 clips/review/草图）
```powershell
python "<WORKSPACE_ROOT>\.agents\skills\anime-s5-drive-upload\scripts\upload_to_gdrive.py" `
  "<SERIES目录>" epNN
```
默认行为：
- 推送 `<SERIES目录>` 到 `gdrive:ai_anime/<系列目录名>`（自动跳过 `clips/**`、`review/**`、`**/storyboards/_refs/**`、`**/__pycache__/**`，只增量传新增或变更文件，避免重复上传大视频）；
- 逐一核验远端 `manifest.json`、`comfyui_api_*.json`、`h3_prompt_*.txt` 及每张参考图/故事板/参考音频的云端存在性与字节大小；
- 顺带只读检查 `gdrive:models/minimax_h3` 权重缓存是否已就绪；
- 写出 **`epNN/h3_jobs/upload_receipt.json`** 与 **`epNN/网盘上传核对单.md`**。

### 方式 B：按需精简/演习/自定义目录参数
- **仅演习核查（不实际上传）**：加 `--dry-run` 预检本地完整性与 `rclone` 待传输清单；
- **只传 `manifest.json` 精准引用的最小文件集**（如仅改了某段提示词或单张故事板，追求秒级同步）：加 `--only-manifest-files`；
- **只校验/上传指定段**：加 `--only-parts S01,S02`；
- **自定义云端目录**：加 `--drive-dir "ai_anime/<自定义云端目录>"`；
- **跳过权重缓存探查**：加 `--skip-cache-check`；
- **一并归档本地成片（可选）**：加 `--include-clips`（默认关闭，仅在需要同时备份本地 `clips/` 时开启）。

> 代理与常见 `rclone` 故障排查（如未开 TUN 时设置 `HTTP_PROXY`/`HTTPS_PROXY`）详见 [`references/gdrive-upload-sop.md`](./references/gdrive-upload-sop.md)。

---

## 2. 第五步收口与交接第六步
<!-- anchor: upload_handoff -->

上传并校验绿灯后，向用户简明汇报：
1. 云端目标路径（如 `gdrive:ai_anime/<系列名>`）与本地对应 `<GDRIVE_ROOT>` 路径提示；
2. 远端校验通过的关键文件数、总字节数与 `manifest_sha256` 前 12 位；
3. `gdrive:models/minimax_h3` 权重缓存探查状态（已就绪 / 尚未预热）；
4. 交付物链接：`epNN/网盘上传核对单.md` 与 `epNN/h3_jobs/upload_receipt.json`；
5. 下一步直达第六步 **`anime-s6-colab-video`**：
   - **CLI 自动出片**：`run_colab_cli.ps1` 会自动读取第五步 `upload_receipt.json` 并验证指纹一致，**免重复上传直接抢 Colab G4/H100 出片**；
   - **Colab 网页端 Notebook**：直接按 `epNN/网盘上传核对单.md` 里的现成参数（`SERIES_DIR`、`EPISODE`、`USE_EXISTING_MANIFEST = True`）开跑。
