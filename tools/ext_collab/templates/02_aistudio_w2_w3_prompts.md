# 02 · Google AI Studio P1-W3 微场次生图与双轨视频提示词模板（V4.9）

> **适用端**：Google AI Studio（按微场次直传 `segment_XX.mp4` + 对应 `ref_clean_frames/*_净参考.jpg` + 本微场次 `cuts.csv` 切片 + 已锁定的圣经与白名单路径）
> **任务**：一次仅输出当前微场次的 `scene_prompts_sXX.json`，零省略、零占位符、可直接通过离线体检与 W4 合稿。

## 一、V4.9 强命名 3 槽位 `image_refs` 铁律（违反必拦截）

每张分镜生图帧必须严格遵守以下固定槽位，**绝不允许翻转槽位或把角色卡塞进 `Image 2`**：
1. **`Image 1`（必填）**：原片净参考帧 `中间文件/原片分析/<ep>/ref_clean_frames/<精确文件名>_净参考.jpg` —— **仅锁俯仰机位、九宫格构图与非摆拍视线**，严禁复刻原片演员脸或字幕噪点。
2. **`Image 2`（必填）**：
   - 若为 `_首帧.png`：绑定本镜同状态场景母图 `场景参考/场景XX_<地点_时态>_母图.png`；
   - 若为 `_尾帧.png`：绑定同段 `_首帧.png`（`分集/<ep>/首尾及关键帧/segment_XX_镜头YY_首帧.png`）；
   - **严禁将任何角色肖像/主体卡放进 `Image 2`**！
3. **`Image 3`（按当前帧可见 `cast_bible` 具名人数确定，无名群演不进 `Image 3`）**：
   - `0` 名可见具名角色（含 0 人空镜或纯无名群演镜头）：省略 `Image 3`（`image_refs` 仅 2 项）；0 人空镜设 `exact_person_count = 0` 并在词中写死 `STRICTLY 0 PERSON(S) IN FRAME`；
   - `1` 名可见具名角色：绑定该角色单人卡（近景/中近景用 `_肖像.png`，中全景/全身用 `_主体.png`）；
   - `>= 2` 名可见具名角色同框：**严禁平铺多张单人卡**！必须指向确定性角色合集缓存路径：`中间文件/在制工作区/<ep>/角色合集缓存/合集_<角色1名>_<角色2名>_<肖像|主体>.png`（角色名按打包清单白名单顺序拼写；历史实名复刻沿用真实历史姓名）。

## 二、5 维 `visual_spec` 与 5 槽位全英文 `image_prompt` 铁律

- **先写 `visual_spec` 再写 `image_prompt`**，二者人数、景别、站位、手持物与视线必须 100% 一致；严禁人物无故正视镜头罚站摆拍。`visual_spec.ref_roles` 必须为列表且长度严格等于 `len(image_refs)`；`visual_spec.subjects_inventory` 长度必须严格等于 `exact_person_count` 且每条均须含非空 6 键（`identity_or_garment`、`grid_pos`、`torso_angle`、`left_hand`、`right_hand`、`gaze_target`）。
- **防多模态风控误杀洗词**：英文提示词严禁出现 `<18` 岁数字（如 `17-year-old`）及 `teenage girl`、`underage`、`high school girl`、`childlike`、`schoolgirl`；年轻女性统一写 `young noblewoman` / `petite young woman` / `youthful anime woman`，服饰避免不必要的 `chest`、`white stockings` 等误杀词。
- **`image_prompt` 必须为纯英文 5 槽结构**（不得出现中文、不得写 `same as bible` 等占位符）：
  1. `1) Reference Mapping & Format:` 写明 `16:9`（或指定画幅）与 `Image 1 / Image 2 / Image 3` 各自锁定的职责；
  2. `2) Camera & Horizon:` 景别、焦段、俯仰机位、地平线/视线高度；
  3. `3) Subjects, Distinct Bone Structures & Non-Staged Pose:` 逐人锁定精确人数、差异化骨相、发型服饰、九宫格位置、肢体/手部持物、非摆拍视线（0 人镜写建筑/载具主体 + `STRICTLY 0 PERSON(S)`）；
  4. `4) Spatial Layers & Environment Cleanliness:` 前/中/背景层次与干净度约束——常规改名短剧执行净空三禁；**历史实名复刻流派 W3 分镜必须保留原片实体历史旗帜、书法条幅/木框书法、牌匾、红纸菜单条、仓库墙体时代标语与编号、作战地图标绘等物理时代物件**，仅清除播出台标、水印、字幕、现代标牌、二维码与 UI 叠层（区别于 Stage A 空镜母图）；
  5. `5) Lighting & Style:` 主光方向色温 + **完整复制 `style_and_cast.json` 的 `visual_style_en`** + 干净度与禁水印句（`Clean crisp rendering... Strictly no watermarks, no "AI generated" text, no platform logos, no subtitles.`）。

## 三、V4.9 双轨视频提示词与台词路由铁律

按本微场次锁定的 `video_model` 二选一（严禁输出 `2026-12-05` 已停服的 `Veo 3.1 Quality` / `Veo 3.1 Fast` / `Omni Flash 1.1`）：
1. **轨道 A · Google Flow（`Omni Flash 1.2` / `Veo 3.1 Lite`）→ 官方 7 要素英文词**：
   - 固定分段：`[1. Subject & Identity]`、`[2. Action & Motion]`、`[3. Environment & Setting]`、`[4. Camera & Framing]`、`[5. Lighting & Color]`、`[6. Style & Texture]`、`[7. Audio & SFX & Constraints]`。
   - **分工锁**：`Omni Flash 1.2` 负责所有具名主角、手势/表情等人物细节动作与**全部露脸开口原生普通话直出**（停用 `LatentSync`）；`Veo 3.1 Lite` 仅限 0 人空镜/载具/爆炸/极简远景背影且 `≤ 8s`（`4/6s` 禁挂角色卡，`8s` `Ingredients <= 3`）。
   - **第 7 项二分**：
     - 露脸开口镜（`Omni Flash 1.2`）：不锁闭嘴，在 `[7]` 写出准确中文普通话台词正文、语气爆发、呼吸停顿与纯物理 SFX，严禁 BGM/字幕；对应 `dialogue_lines[].tts_routing` 填 `SKIP_FLOW_OMNI_NATIVE`；
     - 非开口/空镜/画外音或心声 OS 镜：在 `[7]` 写 `[Silent Emotional Acting — Lips Naturally Closed, No Spoken Dialogue, Pure Environment SFX Only]`；画外音/心声 OS 在 `dialogue_lines[].tts_routing` 保留 `COLAB_INDEXTTS_P3`，但 **`video_prompt` 任何分段严禁写入 `COLAB_INDEXTTS_P3`、`P3` 等内部工序代号**。
   - **Handles、单镜连贯与禁文件名锁**：有尾段余量（`handles_sec > 0`）时 `need_tail_frame` 必须为 `false`，且 `video_assets.end_frame` 必须为 `null`，且 `[2]` 尾段写呼吸起伏/衣角发丝微拂/烟尘飘散等自然延续，**严禁 `Hold posture` / `Hold final pose` 急停**；单镜头连贯拍摄须写 `"In a single unbroken shot, no scene cuts."`，有原片硬切时写 `[AT X.Xs — INSTANT HARD CUT]`；全词明确 `"No on-screen text or subtitles."`，严禁出现 `.png` 等本地文件名，且严禁出现真实历史公众人物英文/中文姓名。
2. **轨道 B · 即梦 `Seedance 2.0` → 中文音画多模态提示词**：
   - 写【全局设定】+ 逐镜【动作/物理指令】【台词（`起始-结束s 人物 [情绪]：内容`）】【音效】；`video_assets` 绑定 `@图片1` 首帧、`@图片2` 角色肖像、`@音频1` `48000Hz` 声线母本；露脸台词 `tts_routing` 填 `SKIP_JIMENG_NATIVE`。

## 四、严格 JSON 输出结构（单代码块，直接存为 `scene_prompts_sXX.json`）

> **继承与尾帧对象硬规**：每段必须逐项继承圣经锁定的 `shot_ids`、`handles_sec` 与 `need_tail_frame`：
> - 当 `need_tail_frame` 为 `false` 时，`tail_frame` 省略或置 `null`，且 `video_assets.end_frame` 为 `null`；
> - 当 `need_tail_frame` 为 `true`（仅允许在 `handles_sec == 0` 时）时，**必须填写完整的 `tail_frame` 对象**（含 `unit_id`、`path`、`exact_person_count`、`image_refs`、`visual_spec`、`image_prompt`，其中 `image_refs[0]` 为尾帧净参考、`image_refs[1]` **必须精确等于本段 `first_frame_path`**），且 `video_assets.end_frame` 指向该尾帧 `path`。

```json
{
  "schema_version": "4.9", "episode": "第01集", "episode_title": "<剧集标题>",
  "micro_scene_id": "ms_01", "micro_scene_title": "<微场次标题>",
  "style_id": "SXXX", "style_name": "<画风名>", "is_2d_anime": true,
  "p4_profile": "anime_1k", "flow_tier": "paid",
  "author_agent": "aistudio-gemini", "author_run_id": "<如 aistudio_w3_ms01_run01>",
  "visual_style_en": "<完整英文画风母词>",
  "segments": [
    {
      "segment": "segment_01", "shot": "镜头01", "shot_ids": ["shot_01"],
      "start_sec": 0.0, "end_sec": 6.0, "duration_sec": 6.0, "gen_duration_sec": 7, "handles_sec": 1.0,
      "model_route": "Omni Flash 1.2 | Ingredients | 7s", "video_model": "Omni Flash 1.2", "video_mode": "Ingredients",
      "need_tail_frame": false, "is_golden_15s": true, "is_climax": false,
      "scene": "<场景名_时态>", "scene_state": "normal", "characters_in_shot": ["角色01_<新名>"],
      "first_frame_unit_id": "segment_01_镜头01_首帧",
      "first_frame_path": "分集/第01集/首尾及关键帧/segment_01_镜头01_首帧.png",
      "source_clean_ref": "中间文件/原片分析/第01集/ref_clean_frames/<净参考>.jpg",
      "exact_person_count": 1,
      "image_refs": [
        "中间文件/原片分析/第01集/ref_clean_frames/<净参考>.jpg",
        "场景参考/场景01_<地点_时态>_母图.png",
        "分集/第01集/人物/角色01_<新名>_肖像.png"
      ],
      "visual_spec": {
        "ref_roles": ["clean_source_camera_composition_ref", "scene_master_lighting_env_ref", "character_identity_garment_ref"],
        "camera_and_horizon": "...", "spatial_layers": { "foreground": "...", "midground": "...", "background": "..." },
        "lighting_vector": "...", "exact_person_count": 1,
        "subjects_inventory": [{ "identity_or_garment": "...", "grid_pos": "...", "torso_angle": "...", "left_hand": "...", "right_hand": "...", "gaze_target": "..." }]
      },
      "image_prompt": "1) Reference Mapping & Format: ... 2) Camera & Horizon: ... 3) Subjects, Distinct Bone Structures & Non-Staged Pose: ... 4) Spatial Layers & Environment Cleanliness: ... 5) Lighting & Style: ...",
      "tail_frame": null,
      "video_assets": { "mode": "Ingredients", "duration_sec": 7, "handles_trim_at_sec": 6.0, "images": ["..."], "end_frame": null, "audio_refs": [] },
      "dialogue_lines": [
        { "line_id": "EP01_DLG_01", "start_sec": 0.5, "end_sec": 3.0, "speaker": "<新名>", "role_id": "角色01", "voice_mode": "说话", "emotion": "...", "text": "...", "tts_routing": "SKIP_FLOW_OMNI_NATIVE" }
      ],
      "video_prompt_track": "FLOW_EN_7_ELEMENTS",
      "video_prompt": "[1. Subject & Identity] ...\n[2. Action & Motion] ...\n[3. Environment & Setting] ...\n[4. Camera & Framing] ...\n[5. Lighting & Color] ...\n[6. Style & Texture] ...\n[7. Audio & SFX & Constraints] ..."
    }
  ]
}
```

当 `need_tail_frame` 为 `true` 时，该段 `tail_frame` 必填如下完整对象（`image_refs[1]` 须精确等于本段 `first_frame_path`）：
```json
{
  "unit_id": "segment_02_镜头01_尾帧", "path": "分集/第01集/首尾及关键帧/segment_02_镜头01_尾帧.png",
  "exact_person_count": 1,
  "image_refs": ["中间文件/原片分析/第01集/ref_clean_frames/<尾帧净参考>.jpg", "分集/第01集/首尾及关键帧/segment_02_镜头01_首帧.png", "分集/第01集/人物/角色01_<新名>_肖像.png"],
  "visual_spec": { "ref_roles": ["clean_source_camera_composition_ref", "same_segment_first_frame_ref", "character_identity_garment_ref"], "camera_and_horizon": "...", "spatial_layers": { "foreground": "...", "midground": "...", "background": "..." }, "lighting_vector": "...", "exact_person_count": 1, "subjects_inventory": [{ "identity_or_garment": "...", "grid_pos": "...", "torso_angle": "...", "left_hand": "...", "right_hand": "...", "gaze_target": "..." }] },
  "image_prompt": "1) Reference Mapping & Format: ... 2) Camera & Horizon: ... 3) Subjects, Distinct Bone Structures & Non-Staged Pose: ... 4) Spatial Layers & Environment Cleanliness: ... 5) Lighting & Style: ..."
}
```
