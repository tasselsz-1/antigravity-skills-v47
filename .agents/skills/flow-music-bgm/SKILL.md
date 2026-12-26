---
name: flow-music-bgm
description: "生视频后自动BGM配乐（fmusic优先）：产出48kHz WAV、4轨Stems与达芬奇混音清单。触发：「生成BGM」「生视频后配乐」「做配乐」「Flow Music配乐」「自动配乐」「给这一集配乐」「批量生成BGM」「出分轨BGM」「flow-music-bgm」「用fmusic生成」。"
---

# `flow-music-bgm` — 生视频后自动 BGM 配乐工作流（独立 Skill · CLI 脚本优先版）

> **独立定位**：本 Skill 保持**完全独立**（不合并进视频复刻或动漫生成主流程），标准衔接在 **「视频片段已生成完成 → 进达芬奇 / 最终成片混音」之间**，也兼容无视频时仅凭剧本或一句话定制配乐。
> **默认主通道**：本机 **`flowmusic-cli`（`fmusic 0.2.0`，`%USERPROFILE%\.local\bin\fmusic.exe`）**，直连 `flowmusic.app` 消耗用户 Google AI Ultra（Member 档，30,000 积分/月）/ Pro / Plus 独立音乐积分，零额外 API 费用。
> **兜底通道**：仅当需「上传图片/视频片段以画配乐」或 `fmusic` 因接口变更暂不可用时，回退内置 `browser` 子代理操作 `https://flowmusic.app`。

---

## 核心红线与风控铁律（执行前必读）
<!-- anchor: redlines -->

1. **主力账号防风控铁律（严格串行 + 分级节流 + 遇错熔断）**：
   - **严禁并发多开 `fmusic generate`**：绝对禁止拉满服务端 `maxJobs` 并发槽位（Free 2 / Starter 8 / Plus 12 / Ultra 16），全程严格单路串行；
   - **分级冷却间隔（按批量规模与时段动态降速）**：
     - 常规少量（`≤ 10` 首）：每条 Cue 完成后间隔 **5–10 秒** 提交下一条，`generate` 与 `stems` 分轨间间隔 **5 秒**；
     - 连续批量（`> 10` 首）：单条间隔拉大至 **20–30 秒**，每满 **10–15 首** 强制中场休息 **3–5 分钟**；
     - 高峰敏感窗（**北京时间 22:00–01:00 / UTC 14:00–17:00**）：批量任务尽量错峰，若必须执行则直接采用 **20–30 秒** 保守间隔；
   - **遇错分级熔断止损（严禁死循环重试）**：
     - **`HTTP 429`（`RateLimited` / `exit_code=10`）**：`fmusic` 内置退避（`2s→4s→8s` 或 `Retry-After≤60s`）用尽仍失败时，**立即暂停 1–5 分钟**，随后仅单发 1 条试探；
     - **`HTTP 403`（`NoAccess` / `exit_code=9`）或网页端出现 `unusual activity` / `too quickly`**：`fmusic` 默认不重试，**立刻彻底停火至少 30–60 分钟**（复测仍失败则进入 **4–24 小时完全静默期**，期间严禁刷新、连点 Retry 或切浏览器强撞，以免重置服务端风控计时器）；
     - **内容审核拦截（`Blocked` / `exit_code=21`）**：必须先修改提示词/剔除敏感或版权词再生成，**严禁原样反复重试**叠加账号风险分；
   - **单机单进程凭证锁与固定干净出口 IP**：
     - 凭证绝不出本机，严禁托管至第三方中转站；
     - Supabase `refresh_token` 为**单次有效轮换**，同一账号严禁在多台机器或无锁多进程间并发调用（防互相踢废触发 `401 Session expired`）；
     - 登录、续期与生成固定走**同一干净出口 IP**，避免频繁切换国家节点或使用高风险共享机房代理。
2. **Windows 沙箱实测规则**：
   - `fmusic` 需读写用户真实 `AppData` session 目录并联网，在沙箱内会误报 `NotLoggedIn`，**调用 `fmusic` 命令时直接使用 `BypassSandbox: true`**。
3. **商用版权与档位核验**：
   - 每次开工前必跑 `fmusic --json auth status` 与 `fmusic --json credits`；
   - **严禁使用 Free 免费档出商用 BGM**（必须为 `member` / `plus` / `starter`）；
   - 提示词严禁出现真实艺人/作曲家/受版权保护原声带名称；严禁尝试去除 SynthID 水印。
4. **纯器乐双重锁**：
   - 除非用户明确要求带人声歌曲，否则命令行**必加 `--instrumental`**，且提示词开头固定写入 `instrumental only, no vocals, no singing, clean background music bed`。
5. **保护原片无损**：
   - 所有 BGM 裁切、淡入淡出或音画试听预览均输出为新文件，**严禁覆盖已生成的原视频片段或原始无损 WAV**。

---

## 本机 `fmusic` 已验证命令速查（`flowmusic-cli 0.2.0`）
<!-- anchor: fmusic_cli -->

> 若新环境未安装：`uv tool install flowmusic-cli`（Windows 需 `BypassSandbox: true`）。

| 动作 | 实测标准命令 | 说明与实测产物 |
|---|---|---|
| 查登录态 | `fmusic --json auth status` | 核验 `subscription_tier`（非 `free`）与 `access_granted: true` |
| 首次登录 | `fmusic auth login`（建议用户本机终端跑） | 弹浏览器登录一次保存持久化会话；或 Chrome DevTools Console 跑 `copy(document.cookie)` → PowerShell 跑 `Get-Clipboard \| fmusic auth import` |
| 查剩余积分 | `fmusic --json credits` | 开工前 & 完工后记录；实测生成 1 首 + 4 轨分轨约耗 **6 积分** |
| **生成纯器乐 WAV** | `fmusic --json generate "<PROMPT>" --instrumental --model "Lyria 3.5" --format wav -o "<OUT_DIR>" --timeout 600` | 输出 **48 kHz 16-bit Stereo `.wav`**（约 150–180s）+ 同名 `.json` 元数据 |
| **分轨下载（Stems）** | `fmusic --json stems <CLIP_ID> -o "<OUT_DIR>/<CUE>_stems"` | 拆出 4 轨 **48 kHz Stereo `.m4a`**：`_other`（主旋律/弦乐）、`_bass`、`_drums`、`_vocals`（纯器乐时码率极低 ~21kbps，用于验纯净度） |
| **原对话微调/返修** | `fmusic --json chat <CONVERSATION_ID> "<MESSAGE>" --instrumental --format wav -o "<OUT_DIR>"` | 听完后想改节奏/更悲壮/换乐器，沿原对话直接出下一版 |
| 音频参考上传 | `fmusic --json upload "<FILE>"` → `generate ... -a <CLIP_ID>` | 支持最大 4 分钟 / 40 MB 参考音频（可加 `--remove-vocals`） |
| 无缝循环（0 积分） | `fmusic --json loop <FILE_OR_CLIP_ID> -o "<OUT_DIR>" --loop-format wav` | 本地计算无缝循环，不消耗积分 |

---

## 五步执行流程（生视频后 BGM 闭环）

### Step 1：盘点生视频后素材与真实时间轴

优先读取**已生成视频的真实信息**（若尚未生视频，则降级为读取剧本/分镜或用户一句话需求）：
1. **定位目录**：
   - 在具体剧集/项目目录内（如 `分集/第01集/`、`ep01/`）：扫描已生成的视频片段目录（如 `clips/`、`成片/`、`原视频段落/`、`生成视频/` 等）以及对应剧本/分镜/字幕时间轴；
   - 默认 BGM 输出目录：`<episode_dir>/audio/bgm/`（独立零散需求默认 `bgm_output/<YYYYMMDD_slug>/`）。
2. **`ffprobe` 实测成片真实时长与音轨**：
   - 批量读取已生成视频片段的**真实时长、累计总时长、是否已含对白/环境音效轨**；
   - 以**真实成片时间轴**为准划分情绪大段落（原则：60s–180s 单集优先做 1 首递进式完整配乐，后期按节点精剪；> 180s 长片按明显情绪转折拆 2–N 条 Cue），并标出**密集对白段**与**强爆炸/高能音效段**（决定是否必须拆 Stems 分轨与混音避让）。

### Step 2：落盘配乐表 `bgm_cues.json` 与纯器乐提示词

按需查阅 [prompt_templates.md](./references/prompt_templates.md) 获取各题材模板，在 `<output_dir>/bgm_cues.json` 落盘：

```json
{
  "project": "项目或集名",
  "source_video_dir": "<PROJECT_DIR>/clips_or_segments",
  "actual_total_duration_sec": 60.0,
  "output_dir": "<PROJECT_DIR>/audio/bgm",
  "engine": "fmusic-cli",
  "cues": [
    {
      "cue_id": "BGM_01",
      "slug": "songhu_air_raid_60s",
      "scene_range": "segment_01-07 (00:00-01:00)",
      "mood_cn": "情绪弧线描述（起→承→转→合）",
      "duration_target_sec": 60,
      "export_format": "wav",
      "need_stems": true,
      "prompt_en": "instrumental only, no vocals, no singing, clean cinematic underscore bed, ..."
    }
  ]
}
```

- 提示词必须写清：**纯器乐锁 + 主奏/铺底乐器 + BPM + 段落起伏 + 对白/音效留白（`leaving ample room for dialogue and SFX`）**；
- 1–2 条直接开跑；**≥ 3 条批量配乐**先向用户展示简明配乐表确认（除非用户要求直接生成）。

### Step 3：认证检查与串行生成（CLI 优先 / Browser 兜底）
<!-- anchor: serial_generate -->

1. **主通道（`fmusic` CLI，`BypassSandbox: true`）**：
   - 运行 `fmusic --json auth status` 与 `fmusic --json credits`，确认已登录、无多进程抢占同一账号且为付费/赠送档；
   - **严格单路串行**逐条执行 `fmusic --json generate "<prompt_en>" --instrumental --model "Lyria 3.5" --format wav -o "<output_dir>" --timeout 600`；
   - 从返回 JSON 记录 `clip_id`、`conversation_id`、`web_url` 与 `.wav` 路径；
   - 若 `need_stems == true`（凡含对白或强音效的视频成片均建议开启），间隔 **5 秒** 后执行 `fmusic --json stems <clip_id> -o "<output_dir>/<cue_id>_<slug>_stems"`；
   - **动态节流间隔**：`≤ 10` 首间隔 **5–10 秒**；`> 10` 首或处于高峰期（北京时间 **22:00–01:00**）拉大至 **20–30 秒**，且每满 **10–15 首** 强制休眠 **3–5 分钟**；
   - **遇错立即熔断**：`429` 失败停 **1–5 分钟** 后单发试探；`403` / 异常活动立刻停机汇报并冷却 **30–60 分钟**（复测仍拦则静默 **4–24 小时**）；`Blocked` 必须先改词再试；全部完成后再查一次 `fmusic --json credits` 记录实际消耗。
2. **兜底通道（`browser` 子代理）**：
   - 仅当需要上传图片/视频片段让 Flow Music 以画配乐（先将素材拷入 `<Artifact Directory Path>/browser_sandbox/uploads/<filename>`），或 `fmusic` 因非风控接口变更暂不可用时启用；**若主通道触发 `429`/`403` 风控，严禁立刻切浏览器强撞同一账号**，必须先遵守上述冷却期；遇登录或人机验证立刻暂停请用户手动完成，并对照 `BROWSER_HOST_FACTS` 核验。

### Step 4：音轨体检、按需精剪与音画试听预览

1. **全量 `ffprobe` 体检**：
   - 批量校验 `.wav` 与 `_stems/*.m4a` 的文件大小、编码、采样率（应为 `48000 Hz`）、声道数（Stereo）及实际时长一致性；
   - 核验 `_vocals.m4a` 码率（纯器乐通常极低约 20–40 kbps，若异常偏高则提示可能混入哼唱/人声，建议静音 `vocals` 轨或重抽）。
2. **生视频后可选快速贴合（按用户需求执行，绝不覆盖原文件）**：
   - **等长精剪**：若成片为 60s 而生成曲为 178s，用户需要直接可用版时，用 `ffmpeg` 截取指定时间段并加淡入淡出输出 `<cue_id>_cut_<dur>s.wav`；
   - **音画试听预览**：若已有拼好的无配乐成片视频，可按用户要求用 `ffmpeg` 将 BGM 以 `-18 dB` 临时混入输出 `preview_with_bgm.mp4` 供快速试听贴合度（正式成片仍推荐在达芬奇用原无损 WAV + 分轨精混）。

### Step 5：输出 `bgm_manifest.md`（达芬奇成片混音交接单）
<!-- anchor: bgm_manifest -->

在 `<output_dir>/bgm_manifest.md` 落盘完整交接单，包含：
- **生成元数据**：模型、账号档位、消耗积分与剩余积分、`clip_id`、`conversation_id`（附可直接复制的 `fmusic chat` 返修命令）及 `web_url` 试听链接；
- **产物与 `ffprobe` 体检表**：主无损 WAV + 4 轨 Stems（`other / bass / drums / vocals`）的精确路径、采样率、时长与用途；
- **按真实成片时间码的达芬奇混音指南**：
  - 逐段标注成片时间码（如 `00:00–00:11` / `00:11–00:45`）与对应选段建议；
  - 推荐音量（对白/密集音效段 `-18 ~ -24 dB`，空镜/情绪爆发段 `-10 ~ -16 dB`）；
  - 分轨实操建议：对白段单独压低 `other.m4a` `-3 ~ -6 dB`、强爆炸段对 `bass.m4a` 做侧链避让、直接静音 `vocals.m4a`、段落切换加 `0.8s ~ 1.2s` 交叉淡化。
