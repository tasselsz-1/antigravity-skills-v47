# 04 · P2 Flow 4x 选优、持图双检与两轮救急时序细则（V4.9）

> **所属 Skill**：`video-recreation-qc`（由 `SKILL.md` 路由触发）
> **输入**：每页 ≤ 6 张单单元 Pillow 对比图板 PNG（顶部醒目 `Unit_ID` 横幅；左区为原片净参考 + Stage A 母图；右区为带 `1 / 2 / 3 / 4` 序号水印的候选四宫格）+ `page_XX_input.json`。

## 一、识别与看图防呆铁律

1. **严守图板水印**：`unit_id` 必须逐字照抄图片顶部 `Unit_ID` 横幅并与 `page_XX_input.json` 对齐；选图序号 `pick_index` 必须照抄候选图上的 `1 / 2 / 3 / 4` 大号角标，绝不依赖附件文件名顺序。
2. **两步视觉双检**：
   - **第一步（横向构图与一致性）**：对比左区净参考/Stage A 母图与右区 `1..4` 候选图，核验景别、俯仰机位、人数、非摆拍视线、服装配色、角色骨相与场景时态一致；
   - **第二步（细节干净度）**：重点放大排查 `#FFFFFF` 纯白底（角色卡）、五官与眼神自然度、手指/肢体刚体结构、暗部脏噪色块、边缘重影、以及零水印/零平台 Logo/零原片字幕残影。

## 二、两阶段时序锁（严格区分 Round 1 首轮选优 vs Round 2 补救复审）

读取 `page_XX_input.json` 中的 `"round"` 字段，严禁混淆两轮职责：

1. **Round 1（`round = 1`，首轮选优双写）**：
   - 从 `1..4` 中挑选综合最佳图填入 `pick_index`（`1..4`），`chosen_source` 固定为 `"INITIAL"`。
   - 若无影响表达与连贯性的硬伤 → `verdict = "PASS"`（允许不影响剪辑衔接的细微笔触差异，不为微观完美浪费补救机会）。
   - 若命中一票否决硬伤（白底脏/人数错/机位构图跑偏/正面盯镜头罚站/骨相或服饰穿帮/严重手部或五官畸变/场景跨时态冲突/残留水印字幕）→ `verdict = "REMEDY"`，必须填写 `remedy_category` 与完整的 **5 槽全英文 `remedy_prompt`**，驱动 Flow 执行最多 1 次补救重绘：
     - `scene_redraw`：场景结构/时态/净空问题 → 改词整张重绘；
     - `prompt_fix`：朝向/身份/构图/动作/手部/画风错误 → 修改 5 槽英文词整张重绘；
     - `noise_redraw`：仅渲染脏噪/杂点问题 → 保持主语义，强化干净度整张重绘。
   - **重要**：Round 1 **严禁跳过 Flow 补救直接抽救急**；仅当 `page_XX_input.json` 标明该单元在 Flow 已命中不可恢复终态错误（`exit 47 / 43 / 49` 且无候选图）时，方可将 `pick_index` 置 `null`、`verdict` 设为 `"FALLBACK_REQUIRED"`。
2. **Round 2（`round = 2`，Flow 补救轮后复审）**：
   - 图板左区含初选图 + 参考图，右区为 Flow 补救重绘候选 `1..4`。
   - 若补救图过关 → `verdict = "PASS"`、`chosen_source = "REMEDY"`、`pick_index = 最佳新图序号`；若初选图其实优于补救图且满足底线 → `verdict = "PASS"`、`chosen_source = "INITIAL"`。
   - 若经 1 次 Flow 补救后**仍然存在硬伤** → 严禁放水！必须判 `verdict = "FALLBACK_REQUIRED"`，交本地 `extract-fallback` 导出 `fallback_jobs.json` 转 AGY `local` / `codex` 定点救急。

## 三、跨页 `reason` 防撞词铁律（严防 `FINALIZE_BLOCKED_FAKE_BULK_PASS`）

每单元中文 `reason` 必须同时满足：
1. 长度 **≥ 12 个汉字**，且在全批次跨页中**严禁与任何其他单元重复或套用同一句式**；
2. 必须包含三类镜头专属特征词：**[具体人物名或场景物 + 服饰/颜色细节] + [具体动作/表情/视线方向] + [景别/机位/白底或光影细节]**；
3. 主动避开 `page_XX_input.json` 中 `prev_page_reason_hints` 列出的前页句式与高频模板词（禁用“构图准确画质干净通过”“符合参考图无明显问题”）。

## 四、严格输出 JSON Schema（只输出 1 个 JSON 代码块）

```json
{
  "schema_version": "4.9",
  "batch_id": "批次01",
  "page_index": 1,
  "round": 1,
  "inspector_agent": "gemini-desktop",
  "units": [
    {
      "unit_id": "segment_01_镜头01_首帧",
      "pick_index": 2,
      "verdict": "PASS",
      "chosen_source": "INITIAL",
      "reason": "绯琳红卷发配米白双交叉绑带蕾丝衬衣与兰薇宝蓝金领骑士服床畔平视中近景对望自然，光影干净无畸变",
      "remedy_category": null,
      "remedy_prompt": null,
      "defect_tags": []
    },
    {
      "unit_id": "segment_02_镜头01_首帧",
      "pick_index": 3,
      "verdict": "REMEDY",
      "chosen_source": "INITIAL",
      "reason": "门前兰薇深栗长发与宝蓝鎏金护颈背影比例正确，但3号候选右手出现六指畸变且深胡桃木房门左下角多出英文牌匾字样",
      "remedy_category": "prompt_fix",
      "remedy_prompt": "1) Reference Mapping & Format: ... 2) Camera & Horizon: ... 3) Subjects, Distinct Bone Structures & Non-Staged Pose: ... 4) Spatial Layers & Environment Cleanliness: ... 5) Lighting & Style: ...",
      "defect_tags": ["hand_distortion", "forbidden_plaque_text"]
    }
  ]
}
```

## 五、同场景连续性复审（Pass 2 · 同会话追问）

完成同段候选选优后，按场景时序拼接各段初选图并在同一会话复审骨相、服饰、光影和机位连续性。可以用 `overrides` 为特定 `unit_id` 更换可用 `pick_index`，或将 `PASS` 改判为 `REMEDY` 并提供完整 `remedy_prompt`。覆盖字段与普通单元结果一致，未覆盖单元沿用首轮结果。

```json
{
  "schema_version": "4.9",
  "batch_id": "批次01",
  "page_index": 1,
  "round": 1,
  "mode": "scene_continuity_review",
  "continuity_status": "PASS",
  "overrides": {
    "segment_02_镜头01_首帧": {
      "pick_index": 3,
      "verdict": "PASS",
      "reason": "兰薇宝蓝金领骑士服与绯琳红卷发跨段保持一致，侧身回望的中景光线连续。"
    }
  }
}
```
