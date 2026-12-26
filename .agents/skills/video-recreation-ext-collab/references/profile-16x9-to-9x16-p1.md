# 0agy 流派 A（`16:9 → 9:16` · P1 增量）：切镜抽帧与纯 Gemini 4 星形缓存拆片

> 挂载主链路由：`p1.w1`（切镜抽帧） · `p1.w2`（L1/L2 星形底座） · `p1.w3`（L3 缓存出词与 V2 静态帧词解耦） · `p1.w4`（导出 `production_sheet.csv`）。
> 核心：`tools/ext_collab/{historical_9x16,historical_9x16_v2,historical_profiles,video_eye}.py` · `templates/historical_9x16_prompts.md`。

## 1. 补入 `p1.w1`：确定性 CFR 切镜、抽帧与动态预检（`hist-cut`）
<!-- anchor: p1_prep -->

1. **切点确定性优先级**：EDL/CSV 人工剪辑表 > TransNetV2（`物理切点清单.json`）> PySceneDetect 本地极速兜底；**严禁大模型估算时间码**。
2. **CFR 0-based PTS 防漂移与 24fps 基准**：VFR 或非零 PTS 老电影必须先转恒定帧率 CFR 母本（默认目标帧率 `24fps`，严禁无故升 60fps），保证本地抽帧与 Gemini `start_offset`/`end_offset` 严丝合缝。
3. **自适应无损抽帧**：内缩 `min(0.15s, duration * 0.12)` + OpenCV 黑帧/模糊避让，无损导出完整 16:9 PNG 首尾帧。
4. **按引擎能力智能拆段**（具体模型见 `sop/models.yaml`）：
   - `video.main`（Omni 1.2 通道）：支持 `3.0–10.0s` 连续时长（`r2v ≤ 7`，支持原生中文开口），仅 `> 10.0s` 时分段；
   - `video.ambient`（Veo 轻量化通道）：仅离散档位 `4s / 6s / 8s`（`r2v ≤ 3`），`> 8.0s` 时分段并记 `trim_handle_sec`；
   - 分段子镜自动标记 `chain_from_prev: true`。
5. **预标注**：OpenCV 光流与亮度跳变标记 `motion_tier == "high_motion_or_flicker"`；结合 `asr_transcript.json` 标记 `has_dialogue`。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py hist-cut `
  --profile historical_9x16 `
  --episode-id "<ep>" --video "<cfr_mp4>" --out-dir "<work_dir>" `
  --cuts "<物理切点清单.json|cuts.csv|edl>" --asr "<asr_transcript.json>" `
  --portraits-dir "<人物参考目录>" --export-clips
```

## 2. 补入 `p1.w2` / `p1.w3`：纯 Gemini 4 星形缓存 L1→L2+L3 拆片（`hist-run`）
<!-- anchor: video_eye -->

- **V2 参数与缓存锁定（`ADR-0007` 硬红线）**：L1 整集根对话锁 **`gemini-4-neon` + `resolution="high"`（280 tok/帧）+ `2.5 FPS` + `store=True`** 建立整集 `L1_episode_turn_id`；L2+L3 同锁 `gemini-4-neon` + `resolution="high"`，推理档位默认 `thinking_level="high"`（允许整链同档切换 `medium`，**全链路严禁使用 `low` 档**），全程保留 `["frames", "audio"]`；默认 `service_tier="flex"` 5 折（重试耗尽直停，仅 `--allow-standard-fallback` 允许切 `standard`）。历史片必须走 `hist-run`，旧 `autopilot` 遇 `shots_manifest.json` 自动硬拒。
- **单次上传 44h 保活与双层并发**：整集 CFR 单次上传复用 `file_uri`（默认不删，保留 44h 供后期 `hist-patch` 复用，直到 `p4.b` 封板再删）。基于整集 2.5 FPS `high` 根缓存向下游分场并行展开 L2/L3（默认 `--scene-workers 3 --star-workers 3 --resume`），禁串行、禁拆 `chain_from_prev`；高动/爆闪尾部追加高帧率补看切片。
- **V2 静态图提示词解耦（全量 AGY 子代理看原帧写词）+ Flow 前置耦合**：L1 产出 `style_anchor_en` / `negative_anchor_en` / `char_tokens` 与 L1 导演圣经/视觉定调包，L2 产出 `scene_lighting_anchor_en`，L3 专注动态视频词与叙事表意锚点（`narrative_intent_zh`）；9:16 静态首尾帧提示词由 `historical_9x16_v2.py` 解耦生成——**默认全量走 `--frame-prompts all_vision --frame-prompts-channel agy`**（严禁对 9:16 跨画幅默认用 Python 盲拼模板省小额造成 P2 更大返工消耗）：`hist-run` 按场次导出 `l3_production/agy_frame_prompt_packs/` 任务包（每批 `≤ 6` 张 1080p 原帧 PNG + 完整 `narrative_intent_zh` / `video_prompt_en` 上下文），由 AGY 独立多模态子代理（`Gemini 4 Neon`，严禁根主控直看图）逐批看原帧写词落盘 `results/`，再跑 `hist-ingest-frame-prompts --strict` 校验并原子回填 `shots_l3.json` 与 `production_sheet.csv`（与下游 GPT 静态审图天然构成跨厂商异源盲审；显式备选 `--frame-prompts-channel codex_sol_bridge|api_vision`）。`shots_manifest.json` 预写 `profile="historical_9x16"`、`target_aspect_ratio="9:16"`、`prelocked_engine`（对白镜锁 Omni）与 `veo_end_frame_stripped`。用量统一计入 `~/.gemini/official_gemini_usage.jsonl`（可用 `video-eye budget` 核查）。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py hist-run `
  --profile historical_9x16 `
  --out-dir "<work_dir>" --service-tier flex --scene-workers 3 --star-workers 3 --resume
# 按 l3_production/agy_frame_prompt_packs/manifest.json 派发 AGY 子代理看原帧写词后回填：
python -X utf8 tools/ext_collab/ext_bridge.py hist-ingest-frame-prompts `
  --out-dir "<work_dir>" --strict
python -X utf8 tools/ext_collab/ext_bridge.py video-eye budget --episode "<ep>"
```

## 3. 补入 `p1.w3` / `p1.w4`：史实豁免、零裁切策略与 Veo/Omni 提示词分化

- **与常规短剧规则消冲突**：本流派为历史老电影 1:1 复刻，中文台账及本地归档沿用史实姓名与肖像，不强制改名换脸。Flow 英文词与临时上传文件名仅用客观外貌、自然语言参考锚定或纯英文中性代号。
- **零裁切 9:16 双策略**（每镜在 L3 显式声明 `must_keep_elements[]`，严禁裁丢左右人物/道具）：
  - **`A_vertical_expand`**：保留完整 16:9 宽度与左右人物，按 L2 `vertical_expansion_bible` 上下扩画；
  - **`B_depth_reblock`**：横向站位重构为前—中—远纵深机位，100% 保留核心人物/道具与 180° 轴线。
- **`video_prompt_en` 按引擎分化（≥80% 聚焦动态演变，不复述首尾帧静态外观）**：
  - **`video.ambient`（Veo 轻量化）**：流畅电影调度长句 + 镜头物理惯性、纵深视差与光影/烟尘/水体介质互动（忌堆静态标签或碎 `[0-1s]` 列表）；
  - **`video.main`（Omni 1.2 主力 · 多图 `r2v` 优先）**：首句必含 `"In a single unbroken shot, no scene cuts."`；**严禁出现本地 `.png` 文件名**（改为自然语言锚定如 `"the boy from the starting frame"`）；**凡涉及复杂动作、多人交互、爆破/落水等物理因果或跨镜空间锚定镜（含非主角关键因果镜），优先直接采用多图 `r2v`（Ingredients，`≤ 7` 图，按同项目站内 UUID / 角色实体图复用规则：起始图 + 过程/结局锚点图 + 场景/空间锚点图 + 角色卡），宁可多等冷却也不强降单图 `i2v` 返工**；**短镜 `handles` 硬红线**：全部剧本核心动作、情绪转折、视线切换与起势必须在 `0.0s ~ effective_duration` 有效正片窗内完成，`handles` 尾部仅写自然物理余势延续；动作节拍与中文对白声音时间点严格对齐；必含 `"No on-screen text or subtitles."`（常规无对白加 `"No dialogue."`，**轰炸/落水/逃难等群体危机远景镜豁免静音封口**，允许保留自然环境人群呼救/惊呼声景）。
- **叙事表意锚点（防“结构对、意思错”）**：每镜 L3 除 `must_keep_elements[]` 外，必须显式写清 1 句**叙事表意（观众静音单看画面必须读懂的核心含义、物理因果、情绪转折及前后镜空间锚点）**，生图与视频词须将该表意转译为可被看见的姿态张力、视线对象、受力方向与环境因果证据（严禁只凑物体清单却演反剧情意思），并同步传给 P2/P4 质检作语义核验依据。
- **W4 验收**：核对 `episode_bible.json`、`scene_XX_lighting.json`、`shots_l3.json` 与 `production_sheet.csv` 的镜号、时间及叙事表意锚点完整性。
