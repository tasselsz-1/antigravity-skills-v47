---
trigger: model_decision
description: >-
  0agy 16:9→9:16 历史老电影 1:1 复刻流派硬宪章（--profile historical_9x16）：切点 CFR 防漂移、零裁切策略 A/B、史实人物豁免改名换脸、官方纯 Gemini 4 动态视频三护栏、静态审图锁 GPT api_vision（gemini-relay 已弃用）、肖像去平光与首尾锚定。凡涉及历史片复刻、16:9 转 9:16、video_eye、gemini_video MCP 或 ab_split_qc 时必须遵守。
---

# `0agy` 流派 A（`16:9 → 9:16` · `--profile historical_9x16`）硬宪章

> **单一事实源分工（防重复）**：本规则仅锁死不可违背的红线；各阶段命令与参数细则已直接并入主链路由（经 `python tools/skill_index.py route <步骤>` 按需加载对应 `< 5KB` 分块卡）：
> `p1.w1..w4`（`profile-16x9-to-9x16-p1.md`） · `p2.waves / p2.qc / vr.fix`（`profile-16x9-to-9x16-p2.md`） · `p4.a`（`profile-16x9-to-9x16-p4.md`）；同画幅 `16:9→16:9` 留空见 `profile-16x9-to-16x9.md`。

## 九条不可违背硬铁律

1. **确定性切点 + CFR 防漂移**：时间码必须来自 EDL/CSV > TransNetV2 > PySceneDetect + 0-based PTS CFR 母本，**严禁 LLM 估算时间码**；按引擎时长智能拆段（`omni-1.2-flash` 3–10s / `veo-lite` 4/6/8s），`chain_from_prev` 子镜必须在静态 PNG 层链式定稿（禁视频抽帧接力）。
2. **零裁切 9:16 重构**：严禁裁丢 16:9 左右核心人物或道具；每镜二选一声明 `A_vertical_expand`（完整留宽 + 上下扩画）或 `B_depth_reblock`（纵深重构 + 180° 轴线）与 `must_keep_elements[]`。
3. **史实人物分层**：豁免常规短剧的改名换脸。中文台账与本地归档沿用史实姓名，重绘锁定史实肖像资产。投喂 Google Flow 的英文词与临时上传文件名仅用客观外貌、自然语言参考锚定或中性代号，防 `PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED`。
4. **官方视频与 L4 三级漏斗**：
   - **L1/L2/L3** 全锁 `gemini-4-neon`（默认 `high`，允许同一星形链一致使用 `medium`，**硬禁 `low`**），全程 `["frames", "audio"]`，离线默认 `service_tier="flex"`（禁静默切 `standard`）。V2 整集 L1 总根锁 `high`（280 tok/帧 · `2.5 FPS` · `store=True`），**L2+L3 星形挂总根/长场 `previous_interaction_id`**吃满 95% 隐式缓存（同一星形链内禁切换模型或思考档位、禁拆 `chain_from_prev`，高动尾部追加 5.5–6.0 FPS）。Files API 整集单次上传保留 44h 至 `p4.b` 封板再删（严禁建整集 260K 显式缓存），历史片强制走 `hist-run` 禁走旧 `autopilot`。
   - **L4-0** 本地 `ffprobe`/OpenCV，放行 720p/1080p 的 9:16，短边 ≥720、宽高比偏差 ≤0.03。仅亮度均值 <3 且标准差 <2 的样本占比 >90% 判黑场，至少 3 样本且最大相邻灰度帧差 <0.05 判静帧。保留暗夜微动与合理 Veo 余量。
   - **L4-1** `api_vision` · `gpt-6.3-astra`（批量 `high` / 深度核查 `max` 走 Responses SSE）抽帧，支持**高分非高危直通阀**（全维 ≥4 且 0 P0/P1、无 `SEMANTIC_MISMATCH` 且非高动/非对白/非特写/**非剧情核心因果·情绪转折·复杂轨迹·跨镜衔接镜**才可跳过 L4-2，`--force-l4-2` 可关闭）。**L4-2** 官方 `gemini-4-hydrogen`（`flex`），强制 `high` + `medium`，默认 `["frames"]`（仅查口型同步显式 `--keep-audio-for-lipsync`），高动升 `4.5 FPS`，`finally` 必删临时片。
5. **静态审图锁 GPT `api_vision`（`0agy` + `gemini-relay` 已弃用）**：全部 9:16 首尾帧对比与 L4-1 抽帧质检统一走 `gpt-6.3-astra`（`openai_api_guard` 私有配置共享并发池与单工作区预算、批量 `high` / 深度终审 `max` 走 Responses SSE、1–5 整数分制 + `enforce_qc_gate` 强拦截）；严禁 AGY 根主控看图，严禁新任务路由至已弃用 `gemini-relay`。
6. **去平光 + 首尾锚定 + 多图 `r2v` 优先**：重绘必须按 L2 光场圣经洗掉肖像平光；常规单动线镜默认「9:16 定稿首帧 + 16:9 原尾帧 → 推演 9:16 尾帧」（例外须显式标 `independent_with_scene_anchor`），过 `hist-qc-frames` 门禁才可生视频。**凡涉及复杂肢体动作、多人交互、爆破/冲击/落水等强物理因果或跨镜空间衔接的镜头（含非主角关键因果镜），优先直接采用 `Omni 1.2 Flash` 多图 `r2v`（Ingredients，`≤ 7` 图，遵循同项目站内 UUID / 角色实体图复用规则：起始图 + 过程/结局锚点图 + 场景/空间锚点图 + 角色卡）**，宁可多等冷却也不为规避多图而强降单图 `i2v` 导致返工。
7. **`video_prompt_en` 分化（≥80% 动态演变）+ 短镜 Handles 有效窗红线 + 灾难呼救豁免**：`veo-lite` 写电影调度长句与物理/介质互动（无对白且 `veo_end_frame_stripped=true` 时按首帧驱动推进）；`omni-1.2-flash` 首句必含 `"In a single unbroken shot, no scene cuts."`，**严禁出现本地 `.png` 文件名**，动作节拍与声音时间点对齐，并显式写 `"No on-screen text or subtitles."`。**短镜 `handles` 硬红线**：凡含裁切 `handles` 余量的镜头（尤其 `< 3s` 短镜），剧本规定的表情转折、视线切换、动作起势与物理因果**必须全部落在 `0.0s ~ effective_duration` 有效正片窗内**，`handles` 尾部仅写自然物理惯性延续，**严禁把有效剧情动作推迟到会被裁切的 `handles` 段**。**灾难/逃难群体呼救豁免**：轰炸、落水、逃难等群体危机远景镜允许保留自然环境人群呼救/惊呼声景，不得一刀切套用闭嘴静音模板导致“无声溺水”。
8. **单镜微创补写（`hist-patch`）与止损铁律**：成片返修时仅对失败镜跑 `hist-patch`（复用 44h `file_uri` + 附定稿 9:16 首尾帧，锁 `gemini-4-neon (high + medium)`，`standard` 档位）；发现首尾帧缺陷（`FRAME_DEFECT`）硬拦退回 P2，单镜默认 2 轮止损（`patch_count >= 2` 返回 `PATCH_LIMIT_REACHED` 建议换引擎或拆短，除非 `--force-patch`），原子写回 `v2+` 至 `shots_l3.json` 与 `production_sheet.csv`。
9. **叙事表意保真与语义错位一票否决（`SEMANTIC_MISMATCH`）**：**结构/画质正确 ≠ 画面表达的意思正确**。P1 每镜必须写明 1 句**叙事表意锚点（观众静音单看画面必须读懂的核心含义、物理因果、情绪转折与前后镜空间锚点）**；P2 静态审图（`hist-qc-frames`）与 P4 视频质检（L4-1/L4-2）入参必须携带本镜叙事意图与前后镜因果上下文——即使五官、光线、构图、人数与干净度全部高分，只要成图/成片**传达的意思与剧本/原镜相悖、因果缺失（如炸飞落水变成淡定蹲地）、动作朝向/起落意图相反（如俯冲下河变成迎面慢跑、入水变成浅水起身）或抹掉跨镜空间锚点导致“瞬移”**，一律标 `P0_BLOCK / SEMANTIC_MISMATCH` 一票否决（帧意已错回 P2 重绘，帧对动偏进 `hist-patch` 或改多图 `r2v`），**严禁凭形式与技术高分放行错意镜头**。
