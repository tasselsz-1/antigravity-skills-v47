# 第一棒 · 窗 1（`P1-切分与ASR窗`）作业子卡

> **定岗与职责**：池 A `gemini-4-hydrogen-medium` 微主管（目标 `12–18 步` · 硬熔断 `≤ 28 步`）+ Colab `--gpu T4` 极速通道（CPU 兜底）。本窗严禁提前写导演脚本或生图词。

## 1. 静态薄卡、6 分钟正片边界与画幅锁定
<!-- anchor: w1_cut_asr -->

1. **静态薄卡**：项目根目录仅维护 `< 1.5k Tokens` `全局设定/全剧世界观与角色注册表.json`，严禁扫描整部长视频。
2. **画幅透传（`--aspect-ratio 16:9|9:16`）**：默认 `16:9` 横屏；竖屏项目 `init` 时显式传 `--aspect-ratio 9:16` 写入 `分集索引.json` 并全链路透传至生图、提示词/投喂、第四棒超分与 FCPXML 1.9。
3. **360s 正片物理锁死**：单集转码、切分与 ASR 100% 物理锁死本集 `360s` 正片（通过 `--skip-intro-sec` / `--skip-outro-sec` 剔除片头片尾）；`.ts / .m2ts / .flv / .mkv` 等 VFR 流先重整为恒定帧率 `正片母本_CFR.mp4`。

## 2. Colab `--gpu T4` 执行 `TransNetV2` + `faster-whisper` 与强制关机

1. **云端执行通道**：优先通过 [`colab-ssh-rclone`](../../colab-ssh-rclone/SKILL.md) 或 `cloud_pipeline.py`（支持 G 盘 `.ipynb` 一键执行器 / `colab_mcp` 直连）在 **Colab `--gpu T4`**（用户已授权，省时 20x，`< 0.1 CU`；`faster-whisper` 自动探测 CUDA `float16` / CPU `int8`）运行：
   - **`TransNetV2` 神经网络切分**（精准识别硬切与慢叠化，抗闪光/爆闪误切）+ `0.15s` 安全内缩防串镜 + 首/中/尾三点抽帧，输出客观 `物理切点清单.json` / `.csv`；
   - **`faster-whisper` 语音识别**：生成带精确起止时间戳与逐句文本的 **`asr_transcript.json`**，供窗 2 与窗 3 零偏差对齐台词时间轴。
   - **强 BGM / 嘈杂原视频零 SSH 去噪 ASR 补强（按需）**：若原片配乐/炮火/环境音极强导致裸 ASR 漏句，可直接执行本机零 SSH 命令 `colab-av --json transcribe "<正片母本_CFR.mp4>" -o "<中间文件/原片分析/第NN集/asr_clean>" --separate-first --gpu T4`（先 Demucs 分离纯净人声干轨再跑 `faster-whisper large-v3-turbo`，任务结束自动释放实例并输出带时间戳 JSON/SRT）。
2. **遇错即停与强校验**：
   - 强校验 `phase1_colab_done.json` 中 **`colab_cpu_verified == true`**（兼容字段，GPU 运行时同样写入；另记 `colab_runtime_verified` + `colab_accelerator`）；失败立即原地停机上报，**严禁 `--force-local`**！
   - 作业无论成败必须经 **`try/finally` 强制 `rm -f /tmp/rclone.conf` + `os.sync()` → `drive.flush_and_unmount()` → `runtime.unassign()` / `colab stop`**，并核验 `Active assignments: 0`、`Usage rate: 0.00/hr`，严禁留孤儿 GPU 实例。

## 3. 净参考源帧、原型预处理与 `build-storyboards`

1. 运行 `clean-source-frames --mask-corner-logo` 裁除上下黑边并柔化角落台标，输出 `ref_clean_frames/*_净参考.jpg`（供分镜生图固定作为 `Image 1` 使用；`contact` 左列仍展示原片全貌）。
2. 若本集含真人原型/历史人物，运行 `prep-prototype-refs` 执行真水平镜像与胸像裁切，输出 `ref_prepared/*_镜像胸像参考.jpg`。
3. 运行 `build-storyboards` 生成 **`1–6` 张 `1600px` 全集故事板总览图**（及 `storyboard_index.json`），供窗 2 `Neon High/XHigh` 一次性通览全集结构。

## 4. 窗 1 标准执行命令

### 方案 B：大 `.ts` 原片先本地预切，再直投 Colab（推荐）

对于 5.6 GB 等大原片，不再为每集上传全片或在 Colab 对全片计帧、远距离 seek。先在本地制作本集约 360 秒上传包，只上传切片、同名 `.clip_meta.json` 及必要项目索引。`prepare-clip` 不运行 TransNetV2、不写第一棒完成凭证，也不豁免本地切镜门禁。

本地命令卡（示例：原片 `720..1080s`，第03集）：

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/cloud_pipeline.py prepare-clip --project-root "<项目根目录>" --episode "第03集" --source-video "<原视频/示例历史剧壮士.ts>" --start-sec 720 --end-sec 1080
```

默认输出 `中间文件/原片分析/第03集/单集切片_待切镜.mp4` 和 `单集切片_待切镜.mp4.clip_meta.json`；标准 JSON 回执为 `PREPARE_CLIP_OK`。默认 `-c copy` 最快；TS → MP4 自动附加 AAC 封装修正。若编码不兼容导致失败，按错误提示用 `--output "<路径>/单集切片_待切镜.ts"` 重试，或加 `--reencode-cfr` 输出 25fps MP4。流拷贝受关键帧边界限制，严格帧级边界请用 `--reencode-cfr`；覆盖已有包需 `--force`。

在 **Colab T4（CPU 兜底）** 中直接执行，替换为云端实际脚本与项目路径：

```bash
python /content/cloud_pipeline.py phase1 --project-root "<云端项目根目录>" --episode "第03集" --start-sec 720 --end-sec 1080 --source-clip "<云端项目根目录>/中间文件/原片分析/第03集/单集切片_待切镜.mp4"
```

- 切片与 sidecar 必须配对上传；`--clip-offset-sec` 显式值优先（包括 `0.0`），否则读取 sidecar 的 `source_start_sec`，再回退本集起点。上述例子自动采用 `720`，切片内部从 `0` 秒处理。
- 未传 `--source-clip` 时，仅自动使用默认命名、非空、sidecar 完整且原片起止区间均匹配本集（误差各 ≤0.5 秒）的切片；不匹配严格忽略，回退原片模式。没有上传原片时，建议始终显式传切片路径及原片起止秒数。
- 云端统一生成/复用 `正片母本_CFR.mp4`；切镜局部范围为 `[0, min(本集跨度, 切片实际时长)]`，绝不在 360 秒切片内 seek 到 720 秒。`物理切点清单.json/.csv` 继续采用原片绝对时间，ASR 对齐及后续 `slice` 继续使用原有标准母本与本集原片区间约定；不要将索引区间改成 `0..360`，也不要再次叠加 offset。
- `phase1`、`run-all` 与直接执行模式均接受两个新参数。显式切片参数应在 Colab 直接执行，不通过不支持参数透传的旧本地 `--trigger-colab-phase1` 入口。保留完成握手与 `try/finally` 自动关机强校验，严禁为此使用 `--force-local`。

### 原片模式命令卡（保持兼容）

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第01集>"
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py init --project-root "<项目根目录>" --episode "第01集" --source-video "<原视频路径>" --source-range "0-360s" [--aspect-ratio 16:9|9:16]
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/cloud_pipeline.py --phase phase1 --project-root "<项目根目录>" --episode "第01集" --skip-intro-sec <片头秒数> --skip-outro-sec <片尾秒数>
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py clean-source-frames --input-dir "<中间文件/原片分析/第01集>" --mask-corner-logo
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py build-storyboards --ep-dir "<中间文件/在制工作区/第01集>"
```

完成后汇报 `≤ 5 行` 落盘路径与 `colab_cpu_verified=true` / `Active assignments: 0` 状态，交棒窗 2。
