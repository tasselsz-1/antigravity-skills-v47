# 03 · P1 独立盲审细则与 JSON Schema（Stage A & W3）

> [!IMPORTANT]
> 仅限常规改名短剧的 Gemini 桌面端手工备选。严禁用于 `--profile historical_9x16`，严禁放行 9:16 裁切或替代 `hist-qc-frames`（1–5分/`enforce_qc_gate`）与 L4 三级漏斗。

> **所属 Skill**：`video-recreation-qc` ｜ **输入**：高清原图（`raw_frames`，`附图 N = 文件名`）或拼板 + 待审 JSON + `cast_bible`/`scene_bible`。

## 一、看图与核对顺序

1. **先锁定附图**：`raw_frames` 按 `附图 N = 文件名` 对应原图；拼板按顶部横幅锁定，禁猜序。
2. **全题材先建档再替换**：均先锁 **`cast_bible`（`style_and_cast.json`）** 替换原片人物，鼓励差异化骨相/年龄肌理/发型/服饰防同质化，**禁拿原片演员外貌否决 `cast_bible`**；原片图在 Stage A 角色仅核时代语境，在 W3 仅核构图/机位/景别/人数/动作/视线。
3. **Stage A 专属核验**（`scope == "stage_a"`）：
   - **角色肖像（Wave 1）**：`image_refs=[]`；对齐 `target_aspect_ratio`（缺省 `16:9`，错判 `aspect_ratio_mismatch`）、100% `#FFFFFF` 纯白底、单人单视免冠胸像（**禁多视图分屏/道具/阴影**；若 `cast_bible` 有自然偏分/眉上碎发从之，仅禁厚刘海遮眼）；对齐 `cast_bible`，多角骨相有区分。**胸像仅核上身可见面部/发型/衣领/领章，袖口/下装/鞋靴由同组 `_主体` 承接，禁因胸像未写袖口或裤鞋判错。**
   - **场景母图（Wave 1）**：`image_refs=[]`；对齐目标画幅、`STRICTLY 0 PERSON(S)` 与净空三禁（无旗帜/现代牌/文字牌匾，**原片人物/旗帜/台标在母图须清空；地图/黑板保留抽象地形线条或粉笔示意而禁写可读文字数字以防乱码属合规净空，严禁因原片有人/旗或地图黑板有中文否决母图**）、不混昼夜/战损态。核查建筑/陈设/载具前**必细扫高清原片暗部、伪装网后与薄雾背景**，禁漏看半遮实景就勒令删除：`scene_bible` 要素在原片实存（含半遮）须保留于真实纵深层位而非删掉；附图为局部抽样，核心架构相容即可；仅当 `scene_bible` 与原片明确矛盾时以原片为准（`notes` 点明），禁在二者间反复摇摆。
   - **角色主体（Wave 2）**：`image_refs` 仅 1 项对应 `_肖像.png`；对齐画幅、全身站立、`#FFFFFF` 纯白底、空手无地影、材质自洽。**P1 未出图，只核同组 `_肖像` 词与 `cast_bible` 一致性，禁判 `portrait_inheritance_unverifiable`。**
4. **微场次 W3 专属核验项**（`scope == "ms_XX"`）：
   - **画幅与竖屏重构图**：`image_prompt` 第 1 槽须声明 `target_aspect_ratio`（错判 `aspect_ratio_mismatch`）。横屏转 `9:16` 水平收窄：左右边缘次要路人/半截食客/虚化前景背肩可自然裁出，只要核心人物与视线完整且 `exact_person_count`/`subjects_inventory`/`STRICTLY N PERSON(S)` 三处自洽，不因未数边缘路人判错（核心漏人、首帧多写未出镜人物、或把人群清零仍必判 `FAIL`；`>10` 无名群演保留密集规模且三处自洽免计尾差）。
   - **图文同源、历史实景保留与换装**：对照附图核动作/景别/机位/持物/非摆拍视线；外貌继承 `cast_bible`，剧情乔装（含茶楼/潜伏/暗访/密室便衣长衫）或战地脱戴帽/盔/外套合规，免判 `cast_costume_drift`。W3 净空仅禁水印/台标/字幕/现代牌/二维码；**历史片原片可见的历史旗帜、军旗、书法挂轴与时代牌匾属真实构图要素，W3 须保留（禁写 `zero flags` 清空原片旗帜或抹平显著挂轴）**。
   - **V4.9 3 槽 `image_refs`**：
     - `Image 1` = `ref_clean_frames/*_净参考.jpg`；
     - `Image 2` = 同态场景母图（`_尾帧.png` 指同段 `_首帧.png`，**禁塞角色卡**）；
     - `Image 3`（仅按**当前帧实际入镜** `cast_bible` 具名角色数判定，勿按后续摇出人数强配，禁为无名群演建卡）：0 省；1 单人 `_肖像/_主体`；`>=2` 用覆盖本帧具名角的 `角色合集缓存/合集_<角1>_<角2>_<肖像|主体>.png`（禁平铺单人卡）。
   - **5 槽英文 `image_prompt`**：纯英文 5 槽，第 5 槽含完整画风母词与禁水印句，零占位符。
   - **双轨视频词与 V4.9 红线**：
     - 禁停服模型（`Veo 3.1 Quality`/`Fast`/`Omni Flash 1.1`）；
     - `Omni Flash 1.2` 管人物/主角/露脸开口（轨道 A `[7]` 为英文视频词：露脸台词正文中文普通话，语气/停顿/SFX/闭唇/禁 BGM 水印**允许英文或中英混写**，仅禁内部路由码与 BGM；`SKIP_FLOW_OMNI_NATIVE` 仅核 `dialogue_lines[].tts_routing`，禁 `LatentSync`；**非露脸画外音/OS 走 `COLAB_INDEXTTS_P3` 且 `[7]` 写无对白闭唇，禁判 `dialogue_prompt_conflict`**）；`Veo 3.1 Lite` 仅限 0 人空镜/载具/爆炸/极简远景且 `≤8s`；
     - 有 Handles 时 `end_frame` 须 `null`，`[2]` 禁 `Hold posture`/`Hold final pose`；全英文词禁历史公众人物真名。

## 二、判定标准（一次给全准确意见，禁反复修改）

- **PASS**：全红线通过；`notes` 写附图具象依据（≥15字）。
- **FAIL**：任一红线或与附图核心冲突即判 `FAIL`。**铁律**：①先细核原片（含暗部/遮挡/背景）与 `cast_bible`/`scene_bible` 再判，禁误判致矛盾；②**单轮列齐全部缺陷**；③`fix_instructions` 给**唯一明确**改法（禁摇摆措辞）并列齐联动字段（`exact_person_count`/`subjects_inventory`/`image_refs`/`image_prompt`/`video_model`/`video_prompt`），自检合规，确保**一轮即过**。
- 顶层 `status`：全 `PASS` 才为 `"PASS"`，否则 `"FAIL"`。

## 三、输出 JSON Schema（仅 1 个 JSON 块）

```json
{"schema_version":"4.9","episode":"第01集","scope":"ms_01","inspector_agent":"gemini-desktop","status":"PASS","units":{"segment_01_镜头01_首帧":{"status":"PASS","notes":"核对附图1：平视中近景构图、视线、3槽image_refs与5槽英文词合规。","issues":[],"fix_instructions":""}}}
```

## 四、同场景连续性复审（Pass 2 · 同会话追问）

逐段精审后传时序原片帧复核跨段骨相、服饰、光影与轴线，仅对问题单元写 `overrides`，禁删既有结论。

```json
{"schema_version":"4.9","episode":"第01集","scope":"ms_01","mode":"scene_continuity_review","continuity_status":"PASS","continuity_summary":"跨段骨相服饰光影连贯。","overrides":{"segment_01_镜头01_首帧":{"status":"FAIL","notes":"跨段服饰与上段不符。","issues":["continuity_costume_drift"],"fix_instructions":"恢复上段深蓝外袍。"}}}
```
