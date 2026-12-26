# 05 · 单帧返修、母图修补与转场重对齐诊断细则（V4.9）

> **所属 Skill**：`video-recreation-qc`（由 `SKILL.md` 路由触发）
> **输入**：待修问题成图 + 原片净参考帧 + 对应 Stage A 人物/场景母图（若做转场重对齐，附带相邻前镜尾帧或后镜首帧）+ 该单元当前 `image_prompt` 与 `visual_spec`。

## 一、三类返修模式识别

先根据用户输入与画面病灶锁定唯一 `fix_mode`：

1. **`single_frame_fix`（单帧定点改图）**：
   - 适用于单张分镜首/尾帧存在局部或整体缺陷（手部畸变、五官崩坏、人数偏差、视线偏移、服化小穿帮、脏噪或文字残留），而 Stage A 母图本身无误。
   - `need_downstream_refresh = false`。
2. **`stage_a_master_fix`（Stage A 人物/场景母图修改）**：
   - 适用于源头角色 `_肖像/_主体` 骨相崩坏/背景发灰非 `#FFFFFF`/服化定型错误，或场景 `_母图` 出现人物剪影/净空三禁违规/时态混淆。
   - **必须设 `need_downstream_refresh = true`**，并在 `affected_units_hint` 中提醒上游修改后需重跑受影响的下游角色合集缓存与引用分镜。
3. **`transition_realign`（相邻镜头转场重对齐）**：
   - 适用于相邻镜头之间出现跳轴（180° 越轴）、主光方向/色温突变、服装细节前后不一致、或前后景别/视线落点无法在达芬奇顺畅切镜。
   - 须对照相邻参考帧写出明确的机位朝向、受光侧与色温对齐策略，填入 `transition_notes` 并将锁定条件直接写入 `remedy_prompt_en`。

## 二、改词硬约束

1. **5 槽全英文 `remedy_prompt_en` 一步到位**：严禁只写“把右手改正常”之类的中文增量碎片，必须输出完整可直接投喂 Flow / 生图引擎的 **5 槽全英文新提示词**（含 `1) Reference Mapping & Format` ~ `5) Lighting & Style`，第 5 槽保留完整画风母词与干净度、零水印标准）。
2. **严守 V4.9 3 槽 `updated_image_refs`**：
   - 除非明确发现槽位错配（例如角色卡误入 `Image 2` 或多人未走角色合集缓存），否则保持原 3 槽路径不变；
   - 若因多人合集图缩放导致单人面部精度下降，可在 `diagnosis_zh` 建议补救方案并在 `updated_image_refs` 按规则标明单人高清母图引用。
3. **禁止公众人物真名与反 AI 网红脸**：保持原设定角色差异化骨相与自然肌理，严禁在英文词中引入真实历史公众人物姓名或塑料磨皮词。

## 三、严格输出 JSON Schema（只输出 1 个 JSON 代码块）

```json
{
  "schema_version": "4.9",
  "episode": "第01集",
  "fix_mode": "transition_realign",
  "unit_id": "segment_02_镜头01_首帧",
  "inspector_agent": "gemini-desktop",
  "diagnosis_zh": "对照相邻前镜 segment_01 卧房3400K左上暖金逆光，当前成图受光误跑至右侧且兰薇宝蓝礼服金扣缺失，导致切镜瞬间光轴跳变。",
  "root_cause": "transition_break",
  "need_downstream_refresh": false,
  "affected_units_hint": ["segment_01_镜头01_首帧"],
  "updated_image_refs": [
    "中间文件/原片分析/第01集/ref_clean_frames/seg_02_shot_02_first_净参考.jpg",
    "场景参考/场景01_欧风贵族卧房_晨昏暖光完好态_母图.png",
    "分集/第01集/人物/角色02_兰薇_主体.png"
  ],
  "remedy_prompt_en": "1) Reference Mapping & Format: ... 2) Camera & Horizon: ... 3) Subjects, Distinct Bone Structures & Non-Staged Pose: ... 4) Spatial Layers & Environment Cleanliness: ... 5) Lighting & Style: ...",
  "transition_notes": "保持画外左侧3400K暖金斜逆光与前镜完全同向，兰薇背身朝向右前方房门，右肩与栗棕长发左侧带暖金发丝透光。"
}
```
