# Antigravity 漫剧工作流规范 — `gpt` 分支（本地 Codex / 云助手专版）

默认使用中文回复用户，除非用户明确要求使用其他语言。

## 1. 分支边界与调用模式

- **执行载体**：本分支面向 **本地 Codex / 云助手** 直接调用本地 Python 脚本与原生高清视觉审图（`reasoning_effort="high"` + 原图直看）。
- **第三方网关隔离**：私有 API 并发守卫模块留置私有主工作区按需使用；本公开分支默认不绑定任何特定第三方供应商，所有推理、修稿与静态审图优先由本地 Codex / 原生模型直接完成。
- **生图/生视频合规边界**：本分支已彻底剥离所有浏览器反检测、行为模拟与页面校验探测代码及规则，**仅保留 100% 完整的防 403 / WAF 客户端限流、随机区间等待、波次冷却、单飞锁、最新 `nano3` 配额池与 429/403 零自动重试熔断机制**。
- **去敏发布态**：本分支经自动化隐私与合规门禁校验，不含真实账号、邮箱、代理出口 IP 或私钥（具体校验状态见 `BRANCH_MANIFEST.json`）；本机常驻多账号隔离推荐放置在用户级默认路径 `~/.gemini/gflow_accounts_isolation.json`（`flow_account_isolation.py` 优先读取，重建代码树不丢失且本目录始终保持零敏感可推 GitHub），或复制 `.agents/skills/video-recreation/scripts/flow_accounts.example.json` 为未跟踪的 `flow_accounts.json`。

## 2. 顶层绝对红线

- **遇错即停、严禁绕行**：任意云端任务、脚本门禁（`verify-*` / `stamp-visual-audit` / `voice-audit` / `quota-*` / `finalize` / `check-delivery` / `build-*fcpxml` / `phase4-*`）返回非零退出码或质检未过时，**一律原地停机上报，严禁 `--force-local`、篡改校验、伪造通过或跳步**。
- **画质干净度与 Colab 释卡**：严禁水印、“AI 生成”字样、平台 Logo、签名、角标或二维码。Colab 作业 `try/finally` 强制清理凭证并 `colab stop`，核验 `Active assignments: 0`。
- **字幕绝对零标点红线（极致版）**：全代码树一切字幕输出（`.srt`/`.vtt`/`.ass`/FCPXML 字幕/字幕时间轴 CSV/达芬奇字幕轨/烧录字幕）严禁出现任何中英文标点与符号（含数字小数点与英文撇号，仅留文字/数字与词句间单空格），统一经 `tools/core/subtitle_contract.py` 清洗与门禁拦截；剧本与 TTS 配音台词保留标点以保语气停顿。
- **独立配音引擎与算力栈（ADR-0011）**：唯一事实源见 `.agents/skills/voice-dubbing-studio/SKILL.md` 与 `tools/dubbing_studio/`（绝对 `1.0x` 零拉伸、单角色 0 切换、Flow `-190ms` 口型对齐）。默认走 Colab 云端并强释卡，严禁静默降级本地；仅显式 `--compute local-gpu --approve-local-gpu` 放行白名单 `VoxCPM 2`。
- **代码树与按需查卡**：先查 `code_tree.gpt.json` 或运行 `python -B tools/skillctl.py query "<主题>"` 与 `python -B tools/skill_index.py route "<口令>"` 定位当前棒次与最小脚本集合，严禁跨棒盲改。

## 3. 核心入口速查

- **代码树索引**：`code_tree.gpt.json` / `governance/.compiled/code_tree.json`
- **视频复刻主链**：`.agents/skills/video-recreation/SKILL.md` · 按棒直达 `video-recreation-{p1,p2,p3,p4,fix}/SKILL.md`
- **0agy 外协与交付台**：`tools/ext_collab/ext_bridge.py` · `.agents/skills/video-recreation-ext-collab/SKILL.md`
- **Flow 限流与客户端等待总规（净版）**：`.agents/rules/flow-automation.md` · `.agents/rules/flow-image-generation.md`
- **原创导演 5 关挑刺规则**：`.agents/rules/original-director-5gates.md`（仅作用于原创/半原创剧本、分镜与成片验收，豁免 1:1 复刻与译制）
- **媒体执行器**：`flow-image-runner` · `flow-video-runner` · `anime-b3-flow-video` · `libtv-video-runner` · `flow-music-bgm` · `voice-dubbing-studio` · `colab-video-translate`
