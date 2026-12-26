# 0agy 流派 A（`16:9 → 9:16` · P2/fix 增量）：首尾帧防贴纸重绘与静态多图门禁

> 挂载主链路由：`p2.waves`（9:16 首尾帧重绘） · `p2.qc`（静态多图硬门禁 `hist-qc-frames`） · `vr.fix`（承接 `REDO_FRAMES` 返修与复检）。
> 上游依赖：消费 P1 产出的 `scene_XX_lighting.json`、`shots_l3.json`、`production_sheet.csv` 与无损 16:9 源首尾帧。

## 1. 补入 `p2.waves`：防贴纸打光与首尾锚定铁律
<!-- anchor: p2_desk -->

1. **彻底洗掉肖像平光**：所有 9:16 首尾帧重绘指令必须强制摒弃历史人物肖像参考图原本的均匀平光/影棚光，严格按 L2 `scene_XX_lighting.json` 中的主光方向/色温、光比、逆光轮廓光、环境色溢（Color Spill）与暗部黑位（Black Level）重新打光。
2. **首帧定锚 → 推演尾帧**：严禁首帧与尾帧独立各自重绘。默认走 **「9:16 定稿首帧 + 16:9 原尾帧 → 推演 9:16 尾帧」**，同场其余镜头统一挂载本场 `anchor_shot_id` 基准帧。
3. **显式例外许可**：仅在大幅摇移、急速拉景、人物完全转身或新主体入画时，允许按 L3 标记 `tail_anchor_mode="independent_with_scene_anchor"`，改以单场基准帧 + 肖像锚定尾帧。
4. **长镜静态星形定稿与零成本接力（根治同镜同场背景跳帧）**：凡同镜头分段（`parent_shot_id` 相同、`chain_from_prev: true`），必须先定稿 1 张共享星形机位主锚点（`camera_anchor_unit_id` / `camera_anchor_path`，**Hop=1**，严禁每段拿宽景母图重绘机位或长链 5–9 跳级联漂移），后续各段尾帧统一锚定主锚点并锁死同层级角色参考（禁 `_主体`/`_肖像` 混漂）；相邻接缝 `seg_k_首帧` 标记 `reuse_prev_end: true` 由 `p2_autopilot.py` / `batch_ops.py organize` 零成本逐字节复用 `seg_{k-1}_尾帧`（严禁重复生图或拿视频压缩抽帧喂下一段），并经 `ext_bridge.py audit-chain-seams` 与跨批次 `[ANCHOR]` 审图条核验 `sha256` 逐字节一致。

5. **Handles 死律 A（含同镜链式小余量例外）、V2 帧词与 P2 Autopilot 衔接**：常规 `video.ambient`（Veo）实际余量 `>0.15s` 时送视频引擎严禁传 `-e`（含省略 `--duration` 默认实出 8s；L3 已预标 `veo_end_frame_stripped`）；**显式例外**：当同镜静态长镜头分段显式声明 `chain_from_prev: true` / `lock_end_frame: true` 且 `handles_sec ≤ 1.0s` 时，允许并强制采用双帧锁定 `i2v`（锁定 `seg_k_首帧` 与 `seg_k_尾帧`，防止 `r2v` 覆写首帧导致切点跳帧）。P2 直接消费 `historical_9x16_v2.py` 产出的完整首尾帧重绘词，并通过 `p2_pack_ingest.py` / `p2_autopilot.py` 自动透传 `remake_profile="historical_9x16"`、`aspect_ratio="9:16"` 与星形锚点/零成本复用字段至多账号 Flow 执行器（与账号名 `flow_profile` 严格隔离）。

## 2. 补入 `p2.qc` / `vr.fix`：静态多图硬门禁（P2 Autopilot / `hist-qc-frames`）
<!-- anchor: p2_qc -->

- **通道锁定（`ADR-0008`）**：
  - **P2 Autopilot 四选一自动审图**：默认走 `codex_sol_bridge`（`CodexSolQcAdapter`），备选 `openai_api`（`OpenAiQcAdapter`），自动注入 `historical_9x16` 目标画幅与零裁切质检规则；
  - **单镜首尾帧配对门禁（`hist-qc-frames`）**：锁 `api_vision`（`OPENAI_BASE_URL=https://api.openai.com/v1` · **`gpt-6.3-astra`** · `tools/openai_api_guard` 私有配置共享并发池与单工作区预算）；严禁 AGY 根主控直接看图，严禁使用官方 Gemini API 或已弃用 `gemini-relay`。
- **评分与强覆写（含 `narrative_meaning_fidelity` 与 `SEMANTIC_MISMATCH` 一票否决）**：严格使用 **1–5 整数分制**（同步对比 16:9 原首尾帧 + 历史肖像 + 9:16 重绘首尾帧，并携带本镜**叙事表意锚点与前后镜空间/因果上下文**），查贴纸感、扩画接缝穿帮、历史人物走样、左右主体遗漏、首尾跳变及**画面表意保真（`scores.narrative_meaning_fidelity`）**；**结构/画质正确但画面表达的意思错了（如情绪神态反差、动作意图相反、关键因果物或空间锚点消失导致“瞬移”或剧情断裂）一律标 `P0_BLOCK` / `SEMANTIC_MISMATCH` 一票否决**，Python `enforce_qc_gate` 会在任意维度 `≤ 3` 分或存在 `P0_BLOCK` 时强制判不通过，拦截“只看构图干净就放水”。
- **放行与回流条件**：仅单组首尾帧过关后才可进入 P3/P4-0 生视频；未过项及后期 `hist-patch` 拦回的 `FRAME_DEFECT` 均归入 `vr.fix` 返修并重过 `hist-qc-frames`。

```powershell
python -X utf8 tools/ext_collab/ext_bridge.py hist-qc-frames `
  --profile historical_9x16 --shot-id "<shot_id>" `
  --orig-first "<16x9_first.png>" --orig-last "<16x9_last.png>" `
  --gen-first "<9x16_first.png>" --gen-last "<9x16_last.png>" `
  --portrait "<角色A_肖像.png>" --portrait "<角色B_肖像.png>" `
  --out-json "<work_dir>/qc_frames/<shot_id>_kf_qc.json"
```
