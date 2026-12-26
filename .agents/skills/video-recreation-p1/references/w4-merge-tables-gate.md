# 第一棒 · 窗 4（`P1-合稿门禁窗`）作业子卡

> **定岗与职责**：**程序先跑**本地零额度确定性合稿，余下判断交 **GPT 双通道（默认 `api`（primary） · `gpt-6.3-astra` 经 `tools/openai_api_guard`；点名切 `codex` · `gpt-6.2-sol` via `codex_sol_bridge`；矩阵见 `sop/channels.yaml`）**，提示词定稿后移交 GPT 的首站（走 `codex` 时按 [`codex-sol-commander`](file:///~/.gemini/config/skills/codex-sol-commander/SKILL.md) 传 `brief_file` 派单，留存同集 `thread_id` 供 P2/P3/P4 续聊吃缓存）。负责组装 `Wave 1..4` 清单、落盘第一棒全套文稿与三表、同步主稿 SHA-256 并运行对齐终检（纯写盘用 `sandbox="workspace-write"`，执行第 3 节本机门禁 CLI 用 `sandbox="danger-full-access"` 或由 AGY 轻量路由代跑；若需渲染 `.xlsx` 页面看图防截断，该单步交独立 `gemini-4-neon-high`）。

## 1. 组装带 `Wave 1..4` 依赖锁的 `待生图帧清单.json`

写入 `中间文件/在制工作区/第NN集/待生图帧清单.json`，严格分波标注依赖：
- **`Wave 1`**：人物 `_肖像.png`（`character_portrait`）+ 场景 `_母图.png`（`scene`）
- **`Wave 2`**：人物 `_主体.png`（`character_subject`，强依赖 `Wave 1` 过审且经 `prototype-sheet --stage wave1` 放行的 `_肖像.png`）
- **`Wave 3`**：分镜 `_首帧.png`（`frame` / `首帧`，强依赖 `Wave 1/2` 经 `prototype-sheet --stage wave2` 放行的母图）
- **`Wave 4`**：分镜 `_尾帧.png`（`frame` / `尾帧`，仅 `need_tail_frame: true`，强依赖 `Wave 3` 同段 `_首帧.png`）

## 2. 落盘第一棒核心交付文稿与三表（强制主稿 SHA-256 同步）

1. `分集/第NN集/第NN集_剧本故事梗概与逐镜导演脚本.md`
2. `分集/第NN集/第NN集_视频提示词.md` —— **落盘后必须立即原样复制一份至 `中间文件/提示词维护/视频提示词/第NN集/当前主稿.md`，确保两处文件 SHA-256 100% 一致！**
3. `分集/第NN集/第NN集_分镜头脚本.xlsx`（标准 8 列（A4:H4：镜号/景别/角度/摄法/画面内容/对白或音效/时长(s)/备注）；结构详见 [`video-prompt-writer/references/storyboard-script.md`](../../video-prompt-writer/references/storyboard-script.md)）
4. `分集/第NN集/第NN集_台词生成表.xlsx` 及同名 `.csv`（标准 9 列，情绪列用 `情绪导演指令`，兼容旧表列名；全集露脸开口镜均标 **`SKIP_FLOW_OMNI_NATIVE`** 或 `SKIP_JIMENG_NATIVE` 跳过单句 TTS，P3 仅合成心声 OS / 0人画外音 / 旁白）
5. `分集/第NN集/第NN集_字幕时间轴.csv`（UTF-8 BOM）与 `分集/第NN集/第NN集_字幕.srt`（基于 `asr_transcript.json` 与新姓名映射，去除片头片尾后从 `0` 起计）

## 3. 运行第一棒终检硬门禁（非零退出立即原地停机上报）
<!-- anchor: w4_merge_gate -->

```powershell
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py verify-cuts --cuts-csv "<中间文件/原片分析/第NN集/cuts.csv>" --shots-json "<中间文件/原片分析/第NN集/物理切点清单.json>"
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py verify-script-alignment --project-root "<项目根目录>" --episode "第NN集" --require-visual-audit
python <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts/batch_ops.py phase-status --ep-dir "<中间文件/在制工作区/第NN集>"
```

全部 `PASS` 后向根主控回传 `≤ 15 行` 落盘统计与文件链接并销毁退出。
