# 第五步 Google Drive 网盘上传与远端校验手册

---

## 1. 本机固定工具与云端目录约定

| 项目 | 固定路径 / 约定 |
| :--- | :--- |
| `rclone` 可执行文件 | 优先 `%USERPROFILE%\.local\bin\rclone.exe`，其次系统 `PATH` 中的 `rclone` |
| `rclone` 配置文件 | `%USERPROFILE%\AppData\Roaming\rclone\rclone.conf`（严禁打印或泄露内容） |
| 默认 Remote | `gdrive:`（对应本地 Google Drive for Desktop 的 `<GDRIVE_ROOT>\` 或 `<GDRIVE_ROOT>`） |
| 默认云端系列目录 | `gdrive:ai_anime/<SERIES目录名>` |
| 默认云端模型缓存 | `gdrive:models/minimax_h3`（由第六步 `precache_colab_cli.ps1` 预热） |

---

## 2. 两种上传模式对比

| 模式 | 命令行参数 | 行为与适用场景 |
| :--- | :--- | :--- |
| **整工程同步（默认）** | 默认不加额外标志 | 使用 `rclone copy` 同步整个 `<SERIES>`（自动排除 `clips/**`、`review/**`、`**/storyboards/_refs/**`、`**/__pycache__/**`），与第六步 CLI 和 Colab 网页端 Notebook 目录结构 100% 匹配，支持断点续传与增量跳过未变文件。 |
| **最小任务集快传** | `--only-manifest-files` | 仅把 `series.json`、`epNN/episode.json`、`epNN/h3_jobs/*` 及 `manifest.json` 明确引用的 `ref_images` / `ref_audios` 按原相对路径逐一同步到云端，适合第四步改词/换单张故事板后的极速增量推送。 |

---

## 3. `upload_receipt.json` 交接回执契约（供第六步与总控读取）
<!-- anchor: upload_receipt -->

落盘位置：`<SERIES>\epNN\h3_jobs\upload_receipt.json`

关键字段：
- `status`：`"ok"`（仅在全部远端文件存在且字节大小 100% 一致时写出）；
- `remote`：`"gdrive:"`；
- `drive_series_dir`：云端相对路径（例如 `"ai_anime/示例科普动画实验室"`）；
- `drive_full_path`：`"gdrive:ai_anime/示例科普动画实验室"`；
- `episode`：集号（如 `"ep01"`）；
- `manifest_sha256`：本地 `epNN/h3_jobs/manifest.json` 的 SHA256；
- `assets_fingerprint`：本集所有引用参考图、音频、工作流 JSON、提示词文本的相对路径与 SHA256 聚合哈希；
- `verified_files`：每个已核验文件的 `rel_path`、`local_size`、`remote_size`、`sha256`；
- `model_cache`：`gdrive:models/minimax_h3` 的只读探查状态；
- `notebook_params`：可直接粘贴到第六步 `MiniMax_H3_Colab_H200.ipynb` 的配置项（`SERIES_DIR`、`EPISODE`、`USE_EXISTING_MANIFEST`）。

**第六步自动联动逻辑**：
- 第六步 `run_colab_cli.ps1` 启动时会校验 `upload_receipt.json` 的 `manifest_sha256` 与 `assets_fingerprint`：
  - 若与当前本地完全一致 → 自动沿用 `drive_series_dir` 并跳过重复上传；
  - 若本地已更新导致指纹过期 → 自动调用本步 `upload_to_gdrive.py` 刷新同步与远端校验后再启动 Colab GPU，避免云端跑旧版素材或空烧额度。

---

## 4. 常见网络与排查提示

1. **未开 TUN 仅开系统代理**：若 `rclone` 报连接超时，请先在当前 PowerShell 会话注入代理再重跑：
   ```powershell
   $env:HTTP_PROXY = "http://127.0.0.1:<PROXY_PORT>"
   $env:HTTPS_PROXY = "http://127.0.0.1:<PROXY_PORT>"
   ```
2. **`gdrive:` 未找到或鉴权过期**：运行 `rclone listremotes` 检查 remote 名；不要手动把 `rclone.conf` 内容贴入对话或脚本日志。
3. **远端大小不一致报错**：通常是上传中途网络闪断或目标文件被另一端修改；重新执行一次 `upload_to_gdrive.py` 覆盖续传并复核即可。
