# 视觉口型对齐、跨浏览器盲听 HTML 与线性混音交付细则

## 1. 原生音轨视觉口型真值对齐（Flow `-190ms` + 1.0x 谷底重锚）
<!-- anchor: lipsync_flow_190ms -->

1. **提取原生音轨语音岛**（`tools/dubbing_studio/lipsync/native_truth.py`）：拼接干净分镜原片原生音轨，经 `250–3600Hz` 四阶零相位带通滤波分离人声能量包络，剔除遮挡/空镜/远景。
2. **多点视觉滞后标定**（`visual_calibrator.py`）：取 3–4 个近景开口镜头（优先双唇音 `b/p/m`）出 12–24fps 嘴部放大条带，测算 `NATIVE_AUDIO_ONSET - VISUAL_MOUTH_OPEN` 中位数。Google Flow 实测通用常数为 **`0.19s`（`4.5` 帧 @ `24fps`）**，即 `TRUE_VISUAL_LIP_TIME = NATIVE_AUDIO - 0.19s`。
3. **谷底切分 1.0x 重锚与解法 4 长停顿反打藏口型**（`valley_aligner.py`, `srt_and_drt.py`）：绝不拉伸语音；仅在多子句配音的停顿能量谷底无损切分，分别按严格 `1.0x` 原速锚定至对应视觉口型岛起点，句间填充 `-56 dBFS` 自然底噪床并加 `15ms` 余弦淡入淡出（字头 `>=40ms`、字尾 `>=65ms` 气口保护）。
   - **严禁 `> 0.75s` 死静音拔麦断层**：当原画两句间停顿 `> 0.75s` 时，音频保持自然连贯呼吸气口（`0.45–0.65s`），由 `valley_aligner.py` 输出 `cutaway_windows`，经 `srt_and_drt.py` 自动写出 DaVinci Resolve `CUTAWAY / L-CUT` 标记 EDL 与交付清单（遵循同场防 10s 复读原则 A、前句闭口切入反打原则 B、`b/p/m` 闭唇音前 2–4 帧回切原则 C）。
4. **解法 1 同镜连句合并、前缀续写与连贯门禁**（`synth/engine_router.py`, `cast/timbre_lock.py`, `qc/natural_auditor.py`）：
   - 同一连续镜头同角色连说台词通过 `build_shot_group_synth_plan` 合并一次生成；超过 `12s` 的超长段由 `extract_prefix_continuation_tail` 截取上段真实生成音频末尾 `2.0–3.0s` 作上下文前缀续写（禁止重新喂静态固定母本起头）。
   - 同场景同角色相邻句必须通过 `audit_scene_continuity` / `audit_same_scene_timbre_continuity` 连贯门禁：基频中位数漂移 `|ΔF0| <= ±1.5 半音` 且 `<= ±15 Hz`、响度差 `|ΔLUFS| <= ±0.5 dB`、未触发反打的句间静音 `<= 0.65s`。

## 2. 跨浏览器单文件盲听 HTML 与标准交付契约
<!-- anchor: delivery_contract -->

- **单文件盲听/终审 HTML**（`qc/blind_review_html.py`）：全部音频以 `data:audio/...;base64,...` 内嵌，零外部 CDN 与零本地盘符泄漏，原生兼容桌面浏览器（1440px）、iOS Safari（390px）与安卓/微信内置浏览器（360px），支持一键导出标准 Markdown 审核回执。
- **线性混音守恒与母带交付**（`delivery/stem_mixer.py`, `srt_and_drt.py`, `review_video.py`, `gdrive_sync.py`）：
  - 四轨 `48000Hz / 24-bit PCM`（`DX / FX / MX / MIX`）以短 SHA-256 命名；
  - 编辑窗外强制 `outside_dx_max_residual == 0.0` 且 `outside_mix_max_residual == 0.0`；
  - 综合响度 `-16.9 ± 1.0 LUFS`，4x 真峰值 `<= -1.0 dBTP`；
  - 从干净无字幕分镜原片拼接并烧录口型同步 ASS 字幕产出审片 MP4（杜绝旧版错位烧录字幕干扰），同步输出零重叠 `.srt`、DaVinci `.drt` 并与 Google Drive 做 `100%` SHA-256 逐文件对账。
