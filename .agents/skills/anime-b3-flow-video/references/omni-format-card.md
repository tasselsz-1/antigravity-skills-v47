# 动漫分叉点 3（B3）：原即梦提示词 → Google Flow Omni 1.2 Flash 提示词标准格式卡（V1.2 · 已实测封板）

> **封板状态**：✅ **已封板（2026-12-23 · 实测基准：`EP02_S01` 分段 `10s v2c (91/100 PASS) + 5s v2b (97/100 PASS)`）**。  
> **适用范围**：全部经 `anime-s3-storyboard-jimeng` 产出的 18 槽位即梦 `Seedance 2.5` 提示词（及旧版 EP01 即梦提示词），经 `tools/flow_video_adapter` 与本卡规则**无损、逐字段、防误判地对照转译**为 Google Flow `omni-1.2-flash` / 官方 API `gemini-omni-1.2-flash` 英文主干 + 中文对白提示词。  
> **规则溯源**：Google 官方 `omni-1.2-flash` R2V 规范 · 工作区 `flow-automation.md` / `flow-video-runner` / `video-prompt-writer` / `character-scene-style`（V4.7 转场与轴线法则） · 公开解耦契约 `governance/contracts/flow-video.yaml` · 长期记忆 `MEM-0021` / `MEM-0024` 与实盘盲测复盘。

---

## 一、核心底线（先守 10 条红线，再写正文）
<!-- anchor: format_card -->

1. **先对照原即梦，绝不自由发挥**：每段 Omni 提示词必须 1:1 对照原 `epNN/prompts/2_视频_SXX.txt`（若为缺逐镜 `镜头：` / 逐镜禁止项的旧格式提示词，须先补全逐镜景别、切镜类型、台词时间窗与逐镜禁止项，再转译）。
2. **绝不传纯灰四宫格故事板**：黑白 `2×2` 故事板仅作导演构图文字蓝图（或仅用于 LibTV `HappyWan` / 即梦 `Seedance 2.5`）；传给 Omni 严格只用 **`≤ 6` 张纯彩图**（双端通吃 Flow 7 图 / API 6 图上限），三视图道具须先 0 成本裁成**单视角图**防多件复制。
3. **纯自然语言按序绑定**：严禁出现 `{{Mixed N}}`、`@图N`、`<FIRST_FRAME>`、`<IMAGE_REF_N>`、`[# Sources]`；严格按上传顺位写 `Image 1..6`（或在同 Flow `--project` 内使用纯英文中性角色卡），并强制附**防白底首帧咒语**。
4. **切镜关系必须显式三分（根治「硬切被演成连贯」）**：
   - **`[HARD_CUT]` 瞬时硬切**（跨景别、跨空间、反打、特写切全景，例如 **镜 3 → 镜 4**）：段首强写 **`INSTANT HARD CUT to ... (strictly NO camera pull-back, NO zoom-out, NO continuous transition from previous shot)`**；**严禁**写 `same camera`、`同机位`、`full spatial continuity` 等诱导连贯拉镜的词！回切前镜构图一律改写为 `Instant hard cut back to Shot 1's wide establishing angle`。
   - **`[SAME_AXIS_CUT]` 同轴切近/切远**：写 `Clean straight cut closer/wider along the same axis (no gradual zoom)`。
   - **`[CONTINUOUS_LOCK]` 刻意连贯或锁死静帧**（如互动三卡锁静帧）：显式写 `Continuous unbroken fixed camera from previous shot (ZERO camera movement, locked static frame)`。
5. **`≤ 10s` 积分折扣优先 + `2→3` 强连贯不强制切分 + 新旧项目分轨铁律**：
   - **Flow 阶梯计费崖点**：**`1–10s` = `3 分/秒` + `1080p` 超分 `0` 分**；`11–15s` 超出部分翻倍 `6 分/秒` + 超分 `+1 分/秒`（`15s` 总计 `65` 分）。
   - **既有 15s 旧项目（不改旧剧本/故事板结构防返工）**：
     - 进入 Flow Omni 分段出片时，**尽可能将每段压在 `≤ 10s` 内**吃满 `3 分/秒 + 免费 1080p` 折扣（标准双段合计 **`45` 分**，省 `31%`）；
     - 优先按真实硬切边界落刀：`镜2→镜3` 可切时拆 **`8s (镜1+2) + 7s (镜3+4)`**；`镜2→镜3` 连贯要求大、主硬切在 `镜3→镜4` 时，改在 **`镜3→镜4` 拆 `10s (镜1+2+3) + 5s (镜4)`**（同为 `45` 分含免费超分）；
     - **`2→3` 强连贯豁免**：若遇 `镜2→镜3` 动作/情绪连贯要求大，**严禁为了凑 `8s+7s` 在 `2→3` 之间强行生硬切分**；优先挪刀至 `镜3→镜4`（`10s+5s` 或 `11s+4s=49` 分）；若全段强连贯无法自然拆开，则保戏走单段 `15s`（`65` 分）或首尾帧接力，绝不以牺牲连贯性换折扣。
   - **新项目 / 后续新立项前置规范（二选一，从源头杜绝拆段返工）**：
     - **路线 N1（Omni 原生最优 · 推荐新项目）**：直接立项为 **`10s 一段`**（每段 2–3 镜，例如 `18×10s = 3 分钟`，单段 `30` 分 + `0` 分 `1080p` 超分，天然免拆段、台词最松弛、全段解锁 `≤10s` 尾帧锚定；**旧项目不做修改，防止返工**）；
     - **路线 N2（需同时兼容即梦/LibTV 15s 四宫格时）**：在剧本分镜与提示词编写阶段**刻意把「镜 2 → 镜 3」设计为非连续的清晰硬切边界**（换景别/换主体/阶段动作收束），使每段 15s 天然适配 `8s + 7s` 黄金 `≤ 10s` 折扣分段。
6. **对白与声音双净原则**：Omni 英文写画面/调度/音效，简体中文放引号内写对白，**严格保留原即梦每镜的台词起止余量与“每句只说一次”要求**；无对白人物镜加 `No dialogue, lips naturally closed`；整集需后期走 `voice-dubbing-studio` 拉齐音色时，末尾必锁 `Strictly no background music bed`。
7. **账号与生图降档分工红线**：
   - **生视频**：仅限 **Flow 1 号 `account_1` / 2 号 `account_2`**（720p 原生 → 验片定稿 → 冷却 `≥10m` 后按需升 1080p，R2V 波内 `95–125s`、`S2S ≥ 210s`、单波 `2–4` 条、波间 `12–15m`、`≤ 12 条/h`），**严禁碰 3 号**；
   - **改故事板/出彩首帧（0 积分）**：仅限 **Flow 3 号 `account_3`**；**`nano3` 额度不足时默认自动降档 `nano2`（0 积分）**。
8. **跨段局部/结果态接戏换图铁律（实证沉淀）**：
   - 当分段后的下游独立镜头（如 `Part B` 全景）只需呈现某道具的**局部或结果态**（例如车头深扎垃圾桶内、仅桶口微露尾翼与两只后轮）时，**严禁继续传入完整白底道具单图**（会诱导 Omni 把整件完整道具画在地面或放大穿帮）；
   - 必须改传**上游已定稿段落的实拍尾帧**作为 `Image 5` 道具结果态参考，并在提示词显式双重加锁：① `NEVER use Image 5 as camera framing or a starting close-up`；② 将场景母图（`Image 6`）锚定为第 1 帧广角机位基准，写死道具小比例与藏匿部位。
9. **随身锚点道具与表演动作「左右手互斥锁」（实证沉淀）**：
   - 当角色同时持有固定手部锚点道具（如右手握放大镜）并需做另一手部表演（如捂嘴笑、指方向、扶眼镜）时，必须在 Block 2 与 Block 3 **显式写死左右手分工**（例：`RIGHT hand firmly holding magnifying glass throughout, never switching to left hand; LEFT hand covers mouth giggling`），杜绝中途换手穿帮。
10. **防“亚空间”双地标同框与上镜防过冲铁律（实证沉淀）**：
    - **上镜防过冲与地标清空**：若镜 1 负责起势、镜 2 负责主体沿赛道/路径运动，镜 1 必须显式写死下游地标 **100% 空旷无人踩踏遮挡**，且动作放行时机压在镜 1 尾段（切镜时主体**尚未越过下镜起点地标**），杜绝切到镜 2 时时空倒流或人物瞬移蒸发；
    - **相邻地标中景双锚点同框（禁写紧跟空地特写）**：当两个空间地标（如斜坡末端与靶心垫）在实景中紧邻相连时，中间运动镜**严禁写紧跟特写平移（tight tracking close-up pan）**——否则模型会为填满 2–3 秒硬造出既无前地标也无后地标的纯地砖真空“亚空间”；必须锁死**低机位固定中景双地标同时入画**（并显式写 `strictly NO disconnected shot of bare empty floor tiles`）。

---

## 二、原即梦 18 槽位 → Omni 1.2 Flash 逐字段 1:1 映射表

| # | 原即梦 `2_视频_SXX.txt` 字段 | Omni 1.2 Flash 对应区块与转译规则 | 常见漏译/翻车避坑点 |
| :-: | :--- | :--- | :--- |
| 1 | 标题行 + 风格/画风（16:9、时长） | **Block 1 `Style & Format Header`**（1 行英文定调：3D CGI, soft GI, 16:9, exact duration） | 去掉 `即梦画布`、`Seedance 2.5`、`四格读取` 等宿主指令 |
| 2 | `{{Mixed N}} @图M：path`（含故事板） | **Block 2 `Asset Reference Binding`**（按固定槽位排序 `Image 1..6`，**剔除纯灰四宫格故事板**） | 绝不留 `{{Mixed}}` / `@图`；三视图道具先裁单视角图；必加**防白底首帧咒语** |
| 3 | `人物：` + `比例与一致性要求：` | **Block 2 角色锚点与身高阶梯**：`Image 1` 优先放多人身高合图，`Image 2..4` 放单人白底图并逐人写死物理锚点 | 严禁遗漏左右方位、包/道具挂侧、配饰有无与鞋袜特征 |
| 4 | `核心道具锁定：` + `道具与动作：` | **Block 2 单件数量锁** + 逐镜动作状态演进（`strictly ONE ..., never duplicate`） | 移动后道具不消失、清空区不冒杂物 |
| 5 | `场景：` + `空间关系：` + `场景图对应：` | **Block 2 空间轴线锁**（绑定 `Image 6` 场景母图，写死左→右 180° 空间坐标） | 明确 `never mirror or flip the left-to-right layout` |
| 6 | `上一段交接：` + `结束状态：` | 分别融入 **首镜起势** 与 **末镜落态**（切忌写成独立静态总结段落） | 物理拆切时 Part B 首镜须承接 Part A 结束状态 |
| 7 | `自然普通话，每句只说一次...` | 写入 **Block 4 `Audio & Constraints`** + 逐镜对白标注 `speaks once, clearly, without repeating` | 防止末尾语速挤压复读 |
| 8 | `镜头1..4｜XX.XX—YY.YY秒` + `镜头：` | **Block 3 `Shot Timeline`**：整数秒方括号 `[a-b s]` + **显式切镜标签**（`INSTANT HARD CUT` / `Clean straight cut` / `Continuous unbroken`）+ 景别/构图占比 | **最关键**：逐镜核对真实关系；**禁止沿用歧义“同机位”**；硬切禁写 `full spatial continuity` |
| 9 | `灯光 氛围：` | 融入对应镜头视觉句末（或全段统一光场放在 Block 1，变化镜单独注明） | 避免与场景母图光色冲突 |
| 10 | `画面：` | 英文精准拆解：主体位置（left/center/right）+ 人物占比（`~38%`）+ 具体动作 + 视线朝向 + 物理因果 | 禁抽象文学词；`do not pull back to the whole room` 等景别锁紧跟特写镜 |
| 11 | `台词：XX.XX—YY.YY秒 说话人：“...”` | 紧跟该镜动作后：`[Speaker] ([age/tone], clear Mandarin, spoken once with natural lip-sync): "原中文台词"`；无台词镜写 `No dialogue, lips naturally closed.` | **必须核对台词时长裕度**：每 1 秒中文 `≤ 4.0` 字；若本镜 `< 3.5s` 且台词 `> 10` 字须优先切段保节奏 |
| 12 | `背景音效：` | 紧跟该镜末：`SFX: ...`（具体物理拟音，与全段 `No background music bed` 配合） | 若后期配音，禁写配乐铺底 |
| 13 | 逐镜 `禁止项：` + `全段禁止项：` | 镜内强红线（如 `no pull-back`, `no flying paper`）留在**该镜括号内**；全局硬禁（无字幕/无角标/无分屏/无素描/无镜像）汇总到 **Block 4** | **禁止把逐镜特化禁止项全部丢弃** |

---

## 三、标准 6 图槽位编排与路径 B 兜底

| 顺位 | 槽位角色 | 规则说明 |
| :-: | :--- | :--- |
| **Image 1** | **多人身高比例合图**（`≥2` 人出场必放） | 1 图锁死身高阶梯与胖瘦差；若仅单人出场则省略，顺位前移 |
| **Image 2..N** | **本段出场单人纯白底立绘**（1–3 张） | 仅传**本段实际出场角色**；若 `4–5` 人出场导致总图 `>6`，优先保留 `storyboards/_refs/` 合图并合并次要配角 |
| **倒数第 2** | **核心道具单视角图 / 上游结果态实拍尾帧** | 多视图道具先裁单视角白底图；**下游独立拆段仅需道具局部/结果态时，必须换传上游实拍尾帧替代完整白底图**，并显式禁借用特写机位 |
| **最后 1 张** | **16:9 场景母图**（或中近景裁切局部母图） | 锁定环境光色与 180° 左→右轴线；纯特写/无全景镜严禁硬塞大广角整屋图 |

> **路径 B（难镜/硬切攻坚兜底）**：若某单镜构图极复杂（特定角度穿帮、多角色遮挡、跨尺度微观），裁出原四宫格对应单格去角标 → 由 **3 号 `account_3`**（`nano3`，额度不足自动降档 `nano2`，0 积分）渲染为 **16:9 纯彩首帧** → 该半段改走 Omni `i2v`（或无对白纯物理动作走 `veo-lite-lp` 0 分 `i2v`）。

---

## 四、可复制标准格式模板（模板 A 通用 4 区块 & 模板 B 拆刀规范）

### 模板 A：通用 4 区块结构（单条 `≤10s` 分段或 `15s` 整段均适用）
```text
[BLOCK 1 · STYLE & DURATION]
Vibrant, heartwarming 3D CGI children's educational animation (Pixar-inspired soft global illumination, warm natural daylight, crisp fabric and prop textures, 16:9 widescreen, <DURATION> seconds).

[BLOCK 2 · ASSET REFERENCE BINDING (CRITICAL)]
- Image 1 (<Group Scale Ref>): Strictly lock exact relative height order: <Tallest> > <Middle> > <Shortest>.
- Image 2..N (<Individual Characters>): <Name> (<exact hair/glasses/goggles/bag/prop left-right anchor rules & left/right hand lock>).
- Image <K> (<Single Prop Ref or Upstream Tail Frame>): Strictly ONE single <prop> (<exact size & orientation>, or aftermath state only with NEVER use as camera framing).
- Image <Last> (<Scene Ref>): Strictly preserve the 180-degree left-to-right spatial layout without mirroring (<left landmarks>; <center>; <right landmarks>).
- White-background isolation: Use all white-background character and prop images strictly as visual appearance references, never as literal white-background starting frames.

[BLOCK 3 · TIMECODED SHOTS & EXPLICIT CUT RULES]
[0-<t1>s] <Shot 1 framing & character height %>. <Subject position, action, physics, eye-line, downstream landmarks kept empty>. <Dialogue once or No dialogue, lips naturally closed.> SFX: <concrete SFX>. (Keep out: <shot-1 specific prohibitions>.)

[<t1>-<t2>s] <CUT TAG: INSTANT HARD CUT to | Clean straight cut to | Continuous unbroken camera from previous shot:> <Shot 2 framing>. <If adjacent-landmark motion: fixed medium-wide showing BOTH landmarks simultaneously, strictly NO bare empty floor tiles.> <Action, dialogue/silent, SFX>. (Keep out: <shot-2 prohibitions>.)

[BLOCK 4 · AUDIO & GLOBAL CONSTRAINTS]
Dialogue rule: Every Chinese line is spoken ONCE only, clearly and unhurriedly, never repeated or cut off. Strictly no background music bed (keep dialogue crisp for voice post-production). Strictly no on-screen text, no subtitles, no captions, no numbers on props/boards, no corner digits, no split-screen grid borders, no grayscale sketch lines, and no mirrored layout.
```

### 模板 B：`≤ 10s` 物理硬切两段拆分对照规范

| 切刀场景 | 拆法（总 15s） | 积分（含免费 1080p） | Part A 内容 | Part B 内容 |
| :--- | :--- | :---: | :--- | :--- |
| **主硬切在 `镜 2 → 镜 3`**（兼容 15s 时的写词默认目标） | **`8s + 7s`**（或 `7s + 8s`） | **`45` 分**（0 分超分） | 镜 1 + 镜 2 | 镜 3 + 镜 4（若镜 3→4 亦硬切，段内仍强写 `INSTANT HARD CUT`） |
| **`镜 2 → 镜 3` 强连贯不硬切，主硬切在 `镜 3 → 镜 4`** | **推荐 `10s + 5s`** *(或 `11s+4s`)* | **`45` 分**（0 分超分） | 镜 1 + 镜 2 + 镜 3（保 2→3 连贯，末尾停在镜 3 定格） | **仅镜 4**（全新全景机位，用上游尾帧接道具局部态，100% 物理硬切） |
| **全段强连贯无法在 `≤10s` 自然落刀**（旧项目兜底） | **不强制切分**：单段 `15s` 或 `i2v` 尾帧接力 | `65` 分（含超分） | 完整 15s 整段保戏 | — |
| **新项目原生立项**（旧项目不改防返工） | **直接 `10s 一段`**（2–3 镜/段） | **`30` 分/10s**（0 分超分） | 独立 10s 完整段（免二次拆段） | — |

---

## 五、提交生视频前 12 项强制自检清单（全绿才允许放行）

1. [ ] 是否已逐镜对照原 `epNN/prompts/2_视频_SXX.txt`，零遗漏动作、台词、音效与**逐镜禁止项**？
2. [ ] 参考图是否 `≤ 6` 张且**零黑白四宫格故事板**、**零三视图未裁切道具**？
3. [ ] 全文是否 `0` 残留 `{{Mixed}}` / `@图` / `<IMAGE_REF>`，且已写明**防白底首帧咒语**？
4. [ ] 全部镜间边界是否均标明 `[HARD_CUT]` / `[SAME_AXIS_CUT]` / `[CONTINUOUS_LOCK]`？
5. [ ] 所有硬切目标镜是否已删除 `same camera`、`同机位`、`full spatial continuity` 等诱导连贯拉镜词汇？
6. [ ] 若做物理拆段，是否已优先吃满 **`≤ 10s` 积分折扣（`3 分/秒 + 免费 1080p`）**，且**遇 `镜2→镜3` 强连贯时不强制在 2→3 硬切**？新立项优先 `10s/段` 或写词刻意断开 `2→3` 连续（旧项目不改结构）？
7. [ ] 每句中文台词是否落在对应镜头内、语速 `≤ 4.0 字/s`、注明 `spoken once, never repeated`，无对白镜写明 `No dialogue, lips naturally closed`？
8. [ ] 角色物理锚点、**双持/动作左右手互斥分工**与 180° 空间轴线是否全部锁死？
9. [ ] 跨段局部/结果态接戏是否已**用上游实拍尾帧替代完整白底道具图**，并显式声明不借用特写机位？
10. [ ] 相邻地标运动镜是否已锁死**双地标同框固定中景**（禁止紧跟空地特写平移造出“亚空间”），且上镜放行时机不越过下镜起点地标、下游地标清空？
11. [ ] 若整集需后期配音，是否已写 `Strictly no background music bed`，且末尾锁死无字幕/无角标/无分屏/无素描/无镜像？
12. [ ] 生视频执行账号是否锁在 1/2 号（禁碰 3 号 `account_3`），且单飞锁与 `720p` 先行→定稿超分规则就绪？
