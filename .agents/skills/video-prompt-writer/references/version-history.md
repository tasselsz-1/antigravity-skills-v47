> 已迁移至 [`sop/CHANGELOG.md`](../../video-recreation/sop/CHANGELOG.md)（本文件保留为历史归档，请勿继续追加）。

# 视频复刻技能版本更新

## v2.0.0（V4.7，2026-11-27）

当前版本：v2.0.0（2026-11-27），上一版：v1.4.0（2026-11-08）。本版全面升级为 **V4.7 按棒解耦双轨原生音画直出规范**：
- **废除“占位符 + `fill-style`”初稿模式**：`第NN集_视频提示词.md` 初稿必须零占位符一步写死画风母词与人物造型，并经 `verify-script-alignment` 与 `当前主稿.md` SHA-256 强制对齐（`fill-style` 仅作跨集画风二次统一刷新备用）。
- **升级双轨原生音画直出**：Google Flow 双主力（`Omni Flash 1.2` 人物细节动作与中文普通话原生开口直出 + `Veo 3.1 Lite` 纯空镜与极简位移）官方 7 要素英文词 vs 即梦 `Seedance 2.0` 中文音画词；永久停用 `LatentSync` 等对口型模型，露脸开口镜标 `SKIP_FLOW_OMNI_NATIVE` / `SKIP_JIMENG_NATIVE` 跳过单句 TTS，Colab `IndexTTS-2.5` / `Fish Audio S2 Pro` / `VoxCPM 2` 仅合成心声 OS/画外音/旁白。
- **切分与分镜门禁升级**：`verify-cuts` 覆盖率硬门禁提升至 `>= 99.5%`；分镜头脚本统一为标准 8 列（`A4:H4`：镜号/景别/角度/摄法/画面内容/对白或音效/时长(s)/备注）。
- **新增 Flow 模型退役门禁**：`>= 2026-12-05` 硬阻断 `Veo 3.1 Quality` / `Veo 3.1 Fast` / `Omni Flash 1.1` 三款退役模型。

## v1.4.0（2026-11-08）

上一版：v1.3.1（2026-11-07）。本版全面接入“主代理绝对零看图（看抽帧/脚本渲染页一律派发用完即焚子代理）”与 `$dual-drama-workflow` 双端分工（第一棒 `{{VISUAL_STYLE}}` / `【待填角色：...】` 占位符、角色改名权唯一归属第一棒，以及第二棒 `batch_ops.py fill-style` 一键回填协议）。

本技能与character-scene-style同步发布。完整累计更新范围、历史版本和归档比较依据统一维护于[联合版本更新说明](../../character-scene-style/references/version-history.md)。本版包括上一版以来的全部当前文件，不仅是6分钟分集与去片头片尾两项。
