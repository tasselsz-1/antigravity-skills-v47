# 0agy 流派 A（`16:9 → 9:16` · P4 增量）：AB 左右分屏与 L4 三级质检

> 挂载主链路由：`p4.a`（生视频入库后、超分/进达芬奇前的成片片段三级质检与返修分流） · `p4.b`（母带封板前附验 `qc_summary.json`）。
> 核心模块：`tools/ext_collab/ab_split_qc.py` + `video_eye.py`（`analyze_temp_video`）。

## 1. AB 等高左右分屏压片与 0 成本 24fps 预览卷（`hist-ab-split` / `hist-ab-preview`）

- **等高零裁切零变形**：左 `16:9` 原片、右 `9:16` 新片按目标高度（默认 `720px`）等比缩放（`scale=-2:{H}:flags=lanczos,setsar=1`），加 `4px` 青色分隔线后水平拼接（`--layout hstack`，如 `1690×720`），绝不拉伸或裁切。
- **时长与音轨对齐**：默认 `duration_mode="orig"`（支持 `tpad` 补齐短片或按 `trim_handle_sec` 截齐 Veo 离散余量）+ `audio_source="orig"` 保留原片音轨；`hist-ab-preview` 默认 `24fps` 输出整集 0 成本预览卷，优先人工初筛，再按需调用付费 L4-1/L4-2。
- **毫秒时间码烧录**：顶部烧录左右标签 + `T=%{pts\:hms}  F=%{n}`（Windows 路径与冒号自动转义），供 L4-2 精准引用缺陷毫秒区间。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py hist-ab-split `
  --profile historical_9x16 --layout hstack `
  --shot-id "<shot_id>" --orig-video "<orig_16x9.mp4>" --gen-video "<gen_9x16.mp4>" `
  --out-video "<qc_dir>/<shot_id>_ab_split.mp4" --height 720 --audio-source orig

# 0 成本 24fps 整集对照预览卷（优先于付费 AI 质检）
python -X utf8 tools/ext_collab/ext_bridge.py hist-ab-preview `
  --profile historical_9x16 --batch-json "<qc_batch_manifest.json>" `
  --out-video "<qc_dir>/episode_ab_preview.mp4" --height 720 --fps 24
```

## 2. 成片三级漏斗（L4-0 → L4-1 → L4-2）
<!-- anchor: vision_qc -->

| 层级 | 合法通道与模型 | 硬护栏与机制 | 拦截重点 |
| :--- | :--- | :--- | :--- |
| **L4-0 本地硬检** | `ffprobe` / OpenCV | 放行 720p/1080p、9:16 宽高比误差 ≤0.03 且短边 ≥720。时长 (0.3, 30]s，只有显式目标才按容差比对。仅亮度均值 <3 且标准差 <2 的抽样帧占比 >90% 判全黑。≥3 帧且最大相邻灰度差 <0.05 判静帧 | 读封装失败、无有效视频流、全黑场、真静帧。保留暗夜微动与合理 Veo 余量 |
| **L4-1 静态抽帧** | `api_vision` · **`gpt-6.3-astra`** | OpenCV 抽 `6%/35%/65%/94%` 合成 2 组 2-up 无损 PNG 图板 + 携带本镜叙事表意/因果上下文 + 1 次 JSON 修复 + `enforce_qc_gate` 硬覆写；**高分非高危直通阀**：全维 ≥4、0 P0/P1、无 `SEMANTIC_MISMATCH` 且非高动/非对白/非特写/**非剧情核心因果·情绪转折·复杂轨迹·跨镜衔接镜**才可跳过 L4-2（`--force-l4-2` 可强制复检） | 跑脸、贴纸平光、扩画黑边/接缝、人物或核心道具丢失、**静态抽帧已暴露的画面表意错位（`SEMANTIC_MISMATCH`）** |
| **L4-2 动态分屏** | 官方 `gemini_official_video` · **`gemini-4-hydrogen`** | 强制 `resolution="high"` + `thinking_level="medium"`，默认 `service_tier="flex"` 5 折与 `["frames"]` 去音频（AI 分屏默认 720p CRF 23 `-an` 轻量化；仅查口型同步显式 `--keep-audio-for-lipsync`）；高动升 `4.5 FPS`；入参必带本镜叙事意图、前后镜因果及对应旁白/台词；`finally` 必删云端临时片 | 运动鬼畜/卡顿、反物理穿模、多出肢体/走位错乱、光影频闪、运镜偏差，以及**结构合规但动态表意错误（因果缺失、有效窗零情绪转折、运动方向/入水起落意图相反，标 `P0/P1 SEMANTIC_MISMATCH`，引用烧录时间码）** |

- L4-0 失败原子落盘 `qc_report.json`，直接返回 `RETRY_VIDEO`，跳过 AB 压片和两级模型调用。

## 3. 质检、单镜微创补写（`hist-patch`）与封板清理

```powershell
# 单镜 L4-0 → 轻量化 AB 分屏 → L4-1（高分非高危可直通）→ L4-2(flex)
python -X utf8 tools/ext_collab/ext_bridge.py hist-qc-video `
  --shot-id "<shot_id>" --orig-video "<orig_16x9.mp4>" --gen-video "<gen_9x16.mp4>" `
  --out-dir "<qc_dir>/<shot_id>" --service-tier flex

# 全集批量并发断点续跑（默认 --qc-workers 3 与 L4-1 直通阀；加 --force-l4-2 全量跑 L4-2）
python -X utf8 tools/ext_collab/ext_bridge.py hist-qc-batch `
  --batch-json "<qc_batch_manifest.json>" --out-dir "<qc_dir>" --stop-on-l4-1-fail --qc-workers 3 --service-tier flex

# 单镜视频词微创补写（复用 44h file_uri + 附定稿 9:16 首尾帧；遇 FRAME_DEFECT 硬拦回 P2，2 轮止损）
python -X utf8 tools/ext_collab/ext_bridge.py hist-patch `
  --out-dir "<work_dir>" --shot-id "<shot_id>" --reason "<缺陷说明>" `
  --qc-report "<qc_dir>/<shot_id>_qc_report.json" --first-frame-9x16 "<9x16_first.png>" --last-frame-9x16 "<9x16_last.png>"
```

- **产物与返修路由**：落盘 `<shot_id>_qc_report.json`、`qc_progress.jsonl`、`qc_summary.json`；
  - `REDO_FRAMES` / `FRAME_DEFECT`（含首尾帧本身即存在 `SEMANTIC_MISMATCH` 表意错误）→ 回退 `p2.qc` / `vr.fix` 重绘首尾帧并重过 `hist-qc-frames`；
  - `RETRY_VIDEO`（含帧意正确但动态演成 `SEMANTIC_MISMATCH` 表意错位）→ 跑 `hist-patch` 原子更新单镜 `v2` 视频词（复杂动作/因果镜升级为多图 `r2v`）后回退 `p4.0` 重跑 `flow-video-runner`（单镜默认 2 轮止损 `PATCH_LIMIT_REACHED`）；
  - 全镜 `PASS` 并核验 `qc_summary.json` 后进 `p4.a` 超分/FCPXML 与 `p4.b` 封板，封板时执行 `video-eye delete --file-name <file_name> --ledger <work_dir>/.video_eye_ledger.json` 清理 44h 云端原片。
