# 第一步：原视频生剧本（`anime-s1-script`）
本卡由 anime-pipeline 索引路由，先运行 sop_route.py

## 目录
- L18: `## 0. 开工前必守的 8 条红线`
- L31: `## 1. 双入口识别`
- L38: `## 2. 入口 A：原视频拆解重构 SOP`
- L67: `## 3. 入口 B：纯原创策划 / 编剧 / 改稿 / 审计 SOP`
- L83: `## 4. 第一步收口与交接第二步`



> **一窗一步（程序门禁 D2 强制）**：本窗口只读本 Skill 及其 references；上下游步骤 Skill 下文只写名字、不给链接，严禁 `read_file`。交接只认磁盘产物（manifest / receipt / 状态文件），下一步请开新窗口或派新蜂群工人。

> **上下游边界**：本 Skill 是 `anime-pipeline` 的**第 1 步**，专注**原视频结构拆解 → 原创剧本与项目总纲落盘**。完成并过 `audit_and_sync.py` 终检后，进入第二步 `anime-s2-character` 做单集增量角色与场景建库。

---

## 0. 开工前必守的 8 条红线
<!-- anchor: redlines -->

1. **只学结构不抄 IP（原创合规红线）**：输入原视频时，只拆解其**钩子节奏、冲突反转节拍、悬念密度、情绪曲线与镜头时长分布**；**严禁**照搬原视频角色名字、外形、商标、原句台词或受版权保护的具体设定，必须 100% 重构为原创角色、亚洲日常社区/家庭场景与直观安全的科学/生活故事。
2. **选题接地气、安全零门槛**（少儿科普默认）：面向 **7–10 岁亚洲小学生（1–4 年级）**，选肉眼可见、伸手可摸、生活日常 1 分钟可安全复现的现象；严禁用火、利器、危险化学品或超纲微观公式。
3. **关键画面必须靠语言说出（视听同频防看不懂）**：面向儿童的有声剧本（含从原视频无声/外语片段改编的剧本）**严禁把关键动作、工具使用、操作步骤、因果变化或弹窗选项做成“无声默剧”**！凡画面里正在做的重要操作、S05 弹出的 **A / B / C 选项图卡**、以及画面指代的具体对象（说实“运动鞋里”，不让孩子猜“这里/它”），**必须通过角色口播台词自然说出口**，让小孩子只听声音也能顺畅理解；去成人网络黑话与刑侦词（用“可疑的地方 / 我明白了”替代“嫌疑人 / 实锤”）。
4. **少儿向零争议用词红线（内容零风险）**：全剧台词、标题与画面提示**严禁出现易引发儿童误解、恐惧、家长投诉或平台风控的争议词汇**——包括毒害/生化/爆炸联想词（如 `毒气鞋`、`毒气球鞋`、`毒气弹`、`防毒`、`毒药`、`剧毒`、`炸弹` 等）、死亡/暴力/血腥词（如 `吓死`、`累死`、`堵死`、`卡死`、`锁死`、`打死`、`杀`、`砍`、`流血` 等）、惊悚/迷信词（如 `闹鬼`、`鬼敲锣`、`幽灵`、`妖怪`、`恐怖` 等）、贬损/自贬词（如 `笨蛋`、`蠢`、`傻瓜`、`废物`、`我太笨了` 等）及低俗排泄/粗话（如 `臭屁`、`放屁`、`屎`、`尿`、`滚` 等）；一律改用童趣直白、阳光正向的生活表达（详表见 [`references/01-series-bible-and-cast.md`](./references/01-series-bible-and-cast.md)）。
5. **固定互动仪式全季 100% 字面一致**（少儿 12×15s 系列）：`S04 尾格引出句`、`S05 固定召唤词（主角单人独白，严禁多声部齐声）`、`S05 吉祥物纯单头四格公式与口头念出 A/B/C 选项句式`、`S06 逐一单镜排查`、`S11+S12 片尾演播台思考板` 全季统一，不随手漂移。
6. **对白控字严格匹配 15 秒语速**：普通剧情/科普段去标点净字数 **25–55 字**（推荐 `35–50 字`，避免 `< 20 字` 干演留白）；**S05 吉祥物互动段**（含口念 A/B/C 三项选项）控在 **42–56 字**（首选 `≤ 52 字`）；非少儿科普的纯无台词动作喜剧另按定位执行。
7. **多模态看图隔离**：拆解原视频时，主窗口**严禁直接打开多张抽帧接触表**；必须派发独立 **`flash` 子代理**（`Model: "flash"`，单批 `≤ 4–6` 张图）读取接触表并落盘纯文本结构拆解单，主窗口仅读文本。
8. **单一事实源与尊重在制生产锁**：改稿先改 `00_项目策划与设定总纲.md` 或 `01`–`0N` 分卷，再跑 `audit_and_sync.py sync` 无损重建 `完整合集_*总稿.md`（UTF-8 无 BOM + `CRLF`）；若已存在下游 `动画制作/`，未经授权严禁修改其中任何已封板文件或已开拍对白。

---

## 1. 双入口识别

- **入口 A：原视频生剧本（拆解重构模式）** — 用户提供本地参考/原视频路径（如 `.mp4`/`.mov`/`.mkv`）或视频拆解资料，要求借鉴其节奏/爆点/结构，生成合规原创剧本。
- **入口 B：纯原创编剧 / 续集 / 改稿与总稿审计（原 `kids-science-script` 完整能力）** — 用户直接给主题、要从零策划整季、加写一集、改单集或体检同步总稿。

---

## 2. 入口 A：原视频拆解重构 SOP
<!-- anchor: video_adapt -->

动手前按需阅读 [`references/04-source-video-adaptation.md`](./references/04-source-video-adaptation.md)：

1. **本地轻量抽帧与音轨提取（必做，零云端成本）**：
   ```powershell
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s1-script\scripts\extract_video_beats.py" `
     "<原视频绝对路径>" `
     --out-dir "<项目根目录>\source_analysis\<原视频简名>" `
     --fps 0.5 --cols 6 --rows 4
   ```
   - 自动输出：`source_meta.json`（时长/分辨率/帧率/场景切点）、`contact_01.jpg..`（带精确时间戳的 6×4 抽帧接触表）、`audio_16k.wav`（16kHz 单声道干声，供可选 ASR）。
2. **可选台词提取（ASR · 零 SSH 去噪优先）**：
   - 若原视频有密集对白且用户未提供字幕稿，优先使用本地字幕文件（`.srt`/`.vtt`）；
   - 若需高精度自动转写，**优先走零 SSH `colab-av` 通道**（免私钥、自动释放 T4，强 BGM 原片加 `--separate-first` 先 Demucs 分离纯净人声再跑 `faster-whisper large-v3-turbo`）：
     ```powershell
     colab-av --json transcribe "<原视频或audio_16k.wav>" -o "<项目根目录>\source_analysis\<原视频简名>" --separate-first --gpu T4
     ```
     （若仅纯人声无配乐可去掉 `--separate-first`；备选回退路径按 `colab-ssh-rclone` 规范运行 [`scripts/colab_asr_worker.py`](./scripts/colab_asr_worker.py) 输出 `asr_transcript.json` 与 `asr_transcript.txt`。）
   - 若为无台词动作片或已有字幕，直接跳过 Colab。
3. **独立 `flash` 子代理视觉拆解（主窗口零看图）**：
   - 派发 `invoke_subagent(TypeName="research" 或 "self", Model="flash")` 分批（每次 `≤ 4` 张接触表）结合 `asr_transcript.txt` 与 `source_meta.json`，输出纯文本 `source_analysis/<简名>/原视频节拍拆解单.md`（开场钩子秒数、核心冲突、每 15 秒情绪转折、笑点机关类型、景别节奏与结尾反转）。
4. **去 IP 原创重构为标准剧本**：
   - 读取 `原视频节拍拆解单.md` + 项目既有 `00_项目策划与设定总纲.md`（若尚无总纲，先按入口 B 流程 A 建总纲让用户点头）。
   - 将原视频的**节奏骨架与爽点结构**映射到我方原创角色、亚洲日常场景与安全科学/生活主题，按 [`references/02-12x15s-beat-formula.md`](./references/02-12x15s-beat-formula.md) 写出 12×15s（或用户指定段数）标准剧本并写入分卷。
   - 跑 `audit_and_sync.py sync` 通过终检后再交接第二步。

---

## 3. 入口 B：纯原创策划 / 编剧 / 改稿 / 审计 SOP
<!-- anchor: script_audit -->

1. **流程 A（立项建总纲）**：读 [`references/01-series-bible-and-cast.md`](./references/01-series-bible-and-cast.md)，用 [`templates/00_series_bible_template.md`](./templates/00_series_bible_template.md) 写 `00_项目策划与设定总纲.md`（锁死角色物理锚点、纯单头吉祥物规范、固定仪式句式与剧目矩阵），先确认再写分集。
2. **流程 B（写新集 / 连续篇）**：先读 `00_项目策划与设定总纲.md`（若下游已有 `动画制作/series.json` 则只读核对最新锁定的角色/场景名），按 [`references/02-12x15s-beat-formula.md`](./references/02-12x15s-beat-formula.md) 与 [`templates/episode_template.md`](./templates/episode_template.md) 写 12×15s 分段剧本，并对照 [`references/03-anti-continuity-errors.md`](./references/03-anti-continuity-errors.md) 防穿帮自检。
3. **流程 C（改单集 / 外部改稿统一）**：对比分卷、总纲与只读参考的下游 `series.json` 差异；换知识点同步更新总纲矩阵；改固定仪式全季 100% 级联统一。
4. **流程 D（自动化审计与总稿重建 · 每次改稿必跑）**：
   ```powershell
   # 只读体检
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s1-script\scripts\audit_and_sync.py" audit "<项目根目录>"
   # 无损重建总稿（UTF-8 无 BOM + CRLF）并终检
   python "<WORKSPACE_ROOT>\.agents\skills\anime-s1-script\scripts\audit_and_sync.py" sync "<项目根目录>"
   ```
   全部绿灯（`Master Sync` 100%、每集 12 段、S04/S05 仪式与口念 A/B/C 选项 100%、字数与画面口播覆盖达标、0 少儿争议词、0 旧设定残留）才算第一步收口。

---

## 4. 第一步收口与交接第二步

向用户汇报：
- 落盘的 `00_项目策划与设定总纲.md`、分卷文件与 `完整合集_*总稿.md`（及若走入口 A 的 `原视频节拍拆解单.md`）；
- 本集出场**角色名单**与**场景名单**（方便第二步直接执行“单集增量建库：已有复用、缺口新建”）；
- 引导进入第二步：**`anime-s2-character`**（「第二步：为 `<项目目录>` 的 `epNN` 做角色与场景单集增量建库」）。
