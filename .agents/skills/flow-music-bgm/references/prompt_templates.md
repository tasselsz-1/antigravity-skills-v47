# Flow Music（Lyria 3 / 3.5）常用视频 BGM 提示词模板库

> 使用原则：每条均内置 `instrumental only, no vocals, no singing, clean background music bed` 纯器乐锁与对白留白约束；按具体场景微调 **BPM** 与 **乐器组合** 即可。

---

## 1. 悬疑 / 反转短剧（Suspense & Plot Twist）
- **潜行调查 / 铺垫（80–90 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, cinematic dark suspense underscore, subtle rhythmic clock ticking, muted low cello ostinato, soft atmospheric synth pad, 84 BPM, minimal intro gradually building unease, clean uncluttered midrange leaving space for dialogue, smooth tail fade out`
- **紧张对峙 / 反转前夜（105–118 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, dramatic thriller tension score, tight staccato strings, pulsing sub-bass, restrained cinematic taiko hits, 112 BPM, rising intensity toward a sharp dramatic pause, crisp studio mix`

## 2. 少儿科普 / 轻松动画（Kids Science & Playful Animation）
- **好奇探索 / 实验室日常（108–120 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, playful curious children animation underscore, bright marimba, pizzicato strings, light acoustic guitar, soft shaker groove, 114 BPM, cheerful bouncy mood, clean airy arrangement leaving room for narration, neat ending`
- **灵光一现 / 揭示原理（118–126 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, uplifting discovery orchestral pop, sparkling glockenspiel, warm woodwinds, upbeat light percussion, 122 BPM, building from gentle wonder to a bright triumphant resolution`

## 3. 治愈 / 温情 / 日常（Warm, Healing & Slice of Life）
- **阳光日常 / 轻快陪伴（92–102 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, warm cozy slice-of-life acoustic score, soft felt piano, fingerpicked acoustic guitar, subtle brushed snare, 96 BPM, gentle nostalgic afternoon warmth, uncluttered midrange for voiceover`
- **感动 / 情感升华（70–78 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, heartfelt emotional cinematic score, expressive solo piano, warm swelling legatos strings, subtle harp arpeggios, 74 BPM, intimate start gently blooming into a touching climax, tender fade out`

## 4. 国风 / 古装 / 仙侠（Chinese Traditional / Guofeng）
- **清雅山水 / 悠然古韵（76–86 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, serene traditional Chinese guofeng underscore, delicate guzheng arpeggios, airy bamboo dizi flute, subtle ambient strings, 80 BPM, poetic mist-mountain atmosphere, clean spacious mix for dialogue`
- **权谋暗涌 / 古风肃杀（92–104 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, tense historical Chinese drama score, rhythmic pipa plucking, deep Chinese tanggu drums, melancholic erhu accent, low orchestral brass swell, 98 BPM, dignified suspenseful drive`

## 5. 热血 / 动作 / 追逐（Action, Chase & Climax）
- **高燃追逐 / 战斗高潮（132–145 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, high-energy cinematic action hybrid score, driving hybrid orchestral strings, punchy epic drums, modern bass pulse, bold brass stabs, 138 BPM, relentless forward momentum with a clean impactful ending`

## 6. 科技 / 科普讲解 / 纪实（Tech & Clean Explainer）
- **现代极简 / 理性讲解（100–110 BPM）**
  > `instrumental only, no vocals, no singing, clean background music bed, modern minimalist tech documentary underscore, crisp muted synth plucks, subtle deep pulse, light electronic hi-hat texture, 105 BPM, focused intelligent tone, very clean midrange leaving maximum clarity for speech`

---

## 达芬奇（DaVinci Resolve）快速混音参考
<!-- anchor: davinci_mix_ref -->

| 场景类型 | 推荐 BGM 音量 | 处理建议 |
|---|---|---|
| 人物密集对白 / 旁白讲解 | `-20 dB ~ -24 dB` | 优先导出 **Stems 分轨**，主旋律轨额外压低 `-3 ~ -6 dB`，或对 1kHz–4kHz 轻微衰减 2 dB |
| 轻度对白 / 氛围铺底 | `-16 dB ~ -20 dB` | 保持节奏底轨稳定，避免频繁忽大忽小 |
| 纯画面空镜 / 情绪高潮 | `-10 dB ~ -14 dB` | 对白结束后用 `0.5s ~ 1.0s` 斜坡平滑推起 |
| 段落切歌衔接 | Crossfade `0.8s ~ 1.5s` | 尽量在画面硬切或音效（Whoosh/转场音）掩护处切换 |
