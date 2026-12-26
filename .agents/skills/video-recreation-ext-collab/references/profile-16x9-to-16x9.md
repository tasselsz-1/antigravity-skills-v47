# 0agy 流派 B（`16:9 → 16:9` · `--profile historical_16x9`）：横屏同画幅 1:1 复刻

> **状态**：**已落地（Active · Phase 5c）**——与流派 A（`16:9 → 9:16`）共用 0agy 底座，挂载到现有主链 `p1.w1..w4` / `p2.waves / p2.qc / vr.fix` / `p4.a / p4.b`，不另立平行路由。
> **核心模块**：`tools/ext_collab/{historical_profiles,historical_9x16,historical_9x16_v2,ab_split_qc,p2_pack_ingest,p2_autopilot,video_eye}.py` · `tools/ext_collab/templates/historical_16x9_prompts.md`。
> **帧率与画幅契约**：源片与目标均为 `16:9` 横屏（默认 `24fps`，严禁无故升 60fps）；构图策略锁 `S_same_aspect_1to1`，严禁无故裁切、上下/左右黑边（letterbox/pillarbox）或比例拉伸。

## 1. 补入 P1（`p1.w1`–`p1.w4`）：确定性 CFR 切镜、V2 拆片与同画幅提示词
<!-- anchor: profile_16x9_p1 -->

1. **CFR 切镜与流派规格写入（`hist-cut --profile historical_16x9`）**：
   - 沿用确定性切点优先级（EDL/CSV > TransNetV2 > PySceneDetect）与 CFR 0-based PTS 防漂移（默认目标帧率 `24fps`）；
   - `shots_manifest.json` 自动写入 `schema_version="historical_16x9_v2"`、`profile="historical_16x9"`、`remake_profile="historical_16x9"`、`orig_aspect_ratio="16:9"`、`target_aspect_ratio="16:9"`、`aspect_ratio="16:9"` 与 `default_fps=24.0`；若显式传入 `--target-aspect` 与流派冲突则硬拒绝。
2. **纯 Gemini 4 V2 整集根缓存拆片（`hist-run --profile historical_16x9` · 遵守 `ADR-0007`）**：
   - 自动切换 11 段全量模板 `tools/ext_collab/templates/historical_16x9_prompts.md`；
   - L1 整集根对话锁 `gemini-4-neon` + `resolution="high"`（280 tok/帧）+ `2.5 FPS` + `store=True`；L2/L3 复用 44h 单次上传 `file_uri` 与 `flex` 5 折，推理档位默认 `high`（允许全链同档 `medium`，**严禁 `low`**）；
   - 全镜 `recomposition_strategy` 默认锁 **`S_same_aspect_1to1`**（同画幅 1:1 忠实构图：原片左右构图、人物相对站位、视线方向、景别透视与道具锚点原样保真，同时输出 `framing_anchor_en` 与兼容键 `vertical_expansion_en`）。
3. **V2 静态首尾帧提示词解耦（全量 AGY 子代理看原帧写词 · `historical_9x16_v2.py`）**：
   - 默认模式升级为 **`--frame-prompts all_vision --frame-prompts-channel agy`**：即使在 16:9 同画幅下也由 AGY 独立多模态子代理（`Gemini 4 Neon`，按场次分批 `≤ 6` 张 1080p 原帧 PNG，严禁根主控直看图）对照原帧与完整 L3 `narrative_intent_zh` / `video_prompt_en` 撰写镜级静态首尾帧提示词，不直接裸依赖原图套泛模板；落盘 `agy_frame_prompt_packs/results/` 后执行 `hist-ingest-frame-prompts --strict` 校验并原子回填（显式可选 `--frame-prompts hybrid` 走零 Token 确定性拼装，或 `--frame-prompts-channel codex_sol_bridge|api_vision` 备选）。
   - 史实人物豁免改名换脸（中文台账保留史实姓名，Flow 英文词与临时上传文件名使用客观外貌/中性代号）；每镜必填 1 句**叙事表意锚点**供 P2/P4 语义门禁核验。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py hist-cut `
  --profile historical_16x9 `
  --episode-id "<ep>" --video "<cfr_mp4>" --out-dir "<work_dir>" `
  --cuts "<物理切点清单.json|cuts.csv|edl>" --asr "<asr_transcript.json>" `
  --portraits-dir "<人物参考目录>" --export-clips

python -X utf8 tools/ext_collab/ext_bridge.py hist-run `
  --profile historical_16x9 `
  --out-dir "<work_dir>" --service-tier flex --scene-workers 3 --star-workers 3 --resume

# 按 l3_production/agy_frame_prompt_packs/manifest.json 派发 AGY 子代理看原帧写词后回填：
python -X utf8 tools/ext_collab/ext_bridge.py hist-ingest-frame-prompts `
  --out-dir "<work_dir>" --strict
```

## 2. 补入 P2 / fix（`p2.waves` / `p2.qc` / `vr.fix`）：16:9 防贴纸重绘、P2 Autopilot 与静态门禁
<!-- anchor: profile_16x9_p2 -->

1. **16:9 防贴纸打光与首尾锚定铁律**：
   - 严禁把历史人物肖像的平光/影棚光直接贴进 16:9 画面，必须按 L2 `scene_XX_lighting.json` 重新匹配主光方向/色温、轮廓光、环境色溢与暗部黑位；
   - 首帧定锚 → 推演尾帧（`16:9 定稿首帧 + 16:9 原尾帧 → 16:9 定稿尾帧`），同场镜头挂载本场 `anchor_shot_id`；同镜分段（`chain_from_prev: true`）一律采用**星形主锚点（`camera_anchor_unit_id`，Hop=1）+ `reuse_prev_end: true` 零成本同源复用 + `audit-chain-seams` 逐字节 `sha256` 强检**（`handles_sec ≤ 1.0s` 链式锁尾支持双帧 `i2v`），严禁产生黑边或左右裁切。
2. **P2 Autopilot 多账号隔离透传（`p2_pack_ingest.py` / `p2_autopilot.py` / `p2_desk.py`）**：
   - 接入 `待生图帧清单.json` 或 `jobs.json` 时自动识别 `remake_profile="historical_16x9"`（或顶层 `profile="historical_16x9"`）并推导/校验 `aspect_ratio="16:9"`（若流派与 `aspect_ratio` 冲突立即报 `CONFLICTING_ASPECT_RATIO`）；
   - **`remake_profile` 与 Flow 账号名 `flow_profile` 严格分栏存储**，永不串位；`p2_autopilot.py` 派发 `flow_image_runner.py` 时将 `"aspect_ratio": "16:9"` 与 `"remake_profile": "historical_16x9"` 写入 `unit_jobs.json`，并在四选一审图时自动传给 `CodexSolQcAdapter` / `OpenAiQcAdapter`。
3. **静态多图硬门禁（`ADR-0008` · `codex_sol_bridge` / `api_vision`）**：
   - P2 Autopilot 四选一审图默认 `codex_sol_bridge`（备选 `openai_api`），自动注入 16:9 零裁切/零黑边/防贴纸/防 `SEMANTIC_MISMATCH` 检查项；
   - 单镜首尾帧配对门禁 `hist-qc-frames --profile historical_16x9` 锁 `api_vision`（`gpt-6.3-astra` · `tools/openai_api_guard` 私有配置共享并发池与单工作区预算），1–5 整数分制含 `narrative_meaning_fidelity` 与 `SEMANTIC_MISMATCH` 一票否决 + `enforce_qc_gate`。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py hist-qc-frames `
  --profile historical_16x9 --shot-id "<shot_id>" `
  --orig-first "<16x9_first.png>" --orig-last "<16x9_last.png>" `
  --gen-first "<gen_16x9_first.png>" --gen-last "<gen_16x9_last.png>" `
  --portrait "<角色A_肖像.png>" `
  --out-json "<work_dir>/qc_frames/<shot_id>_kf_qc.json"
```

## 3. 补入 P4（`p4.a` / `p4.b`）：16:9 AB 分屏、24fps 预览卷与三级质检
<!-- anchor: profile_16x9_p4 -->

1. **AB 零变形分屏（`--layout hstack | vstack`）与 0 成本 24fps 预览卷**：
   - 16:9 原片与 16:9 新片同时支持 **`--layout hstack`**（等高左右分屏，默认，如 `2564×720`）与 **`--layout vstack`**（等宽上下分屏，如 `1280×1444`，更适合高宽细节逐行对比），4px 青色分隔线 + 顶栏毫秒时间码烧录，零裁切零拉伸；
   - 生视频后优先生成 0 成本 24fps 整集预览卷（`hist-ab-preview --profile historical_16x9 --fps 24`）供人工初筛，按需再进付费 L4-1/L4-2。
2. **成片三级漏斗（L4-0 → L4-1 → L4-2）**：
   - **L4-0 本地硬检**：目标宽高比自动切为 **`16:9`（误差 `≤ 0.03`，短边 `≥ 720`）**，保留黑场/真静帧与时长 `(0.3, 30]s` 强检，失败直接返回 `RETRY_VIDEO`；
   - **L4-1 静态抽帧**：`api_vision`（`gpt-6.3-astra`）核验 16:9 同画幅构图保真、无黑边/无裁切、防贴纸光影与 `SEMANTIC_MISMATCH`；高分非高危可直通跳过 L4-2；
   - **L4-2 动态分屏**：官方 `gemini_official_video`（`gemini-4-hydrogen` + `resolution="high"` + `thinking_level="medium"` + `service_tier="flex"` + 默认去音频 `["frames"]`），`finally` 必删云端临时片。
3. **单镜微创补写（`hist-patch --profile historical_16x9`）与封板清理**：
   - `REDO_FRAMES` / `FRAME_DEFECT` 退回 `p2.qc` / `vr.fix`；`RETRY_VIDEO` 复用 44h `file_uri` 跑 `hist-patch --profile historical_16x9 --first-frame <gen_16x9_first.png> --last-frame <gen_16x9_last.png>`（2 轮止损）；
   - 全镜 `PASS` 并核验 `qc_summary.json` 后进 `p4.a` 超分/FCPXML 与 `p4.b` 封板，同步 `video-eye delete` 清理 44h 云端原片。

```powershell
# 16:9 上下分屏（vstack）或左右分屏（hstack）
python -X utf8 tools/ext_collab/ext_bridge.py hist-ab-split `
  --profile historical_16x9 --layout vstack `
  --shot-id "<shot_id>" --orig-video "<orig_16x9.mp4>" --gen-video "<gen_16x9.mp4>" `
  --out-video "<qc_dir>/<shot_id>_ab_split.mp4" --height 720 --audio-source orig

# 0 成本 24fps 预览卷
python -X utf8 tools/ext_collab/ext_bridge.py hist-ab-preview `
  --profile historical_16x9 --layout vstack --batch-json "<qc_batch_manifest.json>" `
  --out-video "<qc_dir>/episode_ab_preview.mp4" --height 720 --fps 24

# 单镜与批量三级漏斗质检
python -X utf8 tools/ext_collab/ext_bridge.py hist-qc-video `
  --profile historical_16x9 --shot-id "<shot_id>" `
  --orig-video "<orig_16x9.mp4>" --gen-video "<gen_16x9.mp4>" `
  --out-dir "<qc_dir>/<shot_id>" --service-tier flex

python -X utf8 tools/ext_collab/ext_bridge.py hist-patch `
  --profile historical_16x9 --out-dir "<work_dir>" --shot-id "<shot_id>" `
  --reason "<缺陷说明>" --qc-report "<qc_dir>/<shot_id>_qc_report.json" `
  --first-frame "<gen_16x9_first.png>" --last-frame "<gen_16x9_last.png>"
```
