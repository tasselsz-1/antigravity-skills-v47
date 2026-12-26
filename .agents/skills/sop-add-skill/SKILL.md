---
name: sop-add-skill
description: "视频复刻SOP新增Skill登记与冲突检查(C01-C12)。触发：「add skill」「接入新Skill」「新增Skill到SOP」「接入复刻skill」「把XX加入SOP」「登记新Skill」「sop-add-skill」。"
---

# SOP 新增 Skill 接入流程（写索引 → 查冲突 → 自动同步 → 发布）

> 唯一事实源：`<WORKSPACE_ROOT>\.agents\skills\video-recreation\sop\ADD_SKILL.md`（第一节）。本 Skill 只规定**执行顺序、确认门禁与验收标准**，细节以手册为准；手册与本文冲突时以手册为准。
> 工作目录：下文命令均在 `<WORKSPACE_ROOT>\.agents\skills\video-recreation` 下运行（下称 VR）。无论当前工作区是哪里，相对路径一律按 `<WORKSPACE_ROOT>` 解析。

## 0. 开工前必读（只读这两份）

1. `read_file` `VR\sop\ADD_SKILL.md` 第一节（第 1–64 行）。
2. `read_file` 待接入 Skill 的 `SKILL.md`（确认 name / description / 触发词 / 用到的模型 / 产物路径）。

## 1. 向用户确认接入参数（一次问齐，用 ask_question；不得自行臆造）

| 参数 | 含义 | 示例（flow-music-bgm） |
| :--- | :--- | :--- |
| `role` | `extension`（挂插槽的可选步骤）/ `executor`（某棒执行器）/ `reference`（参考库） | `extension` |
| `--after` / `--before` | 插在哪两个状态之间（取自 registry `state_order`） | `P3_DELIVERY_VERIFY` → `P4B_MASTER_VERIFY` |
| `--parallel-with` | 可与哪一段并行（可空） | `P4A` |
| `--done-when` | 判定“已完成”的产物路径 | `分集/{ep}/bgm/bgm_manifest.md` |
| `--uses-models` | 只填 `sop/models.yaml` 里的**角色名**，不写具体模型名 | `music.bgm` |
| 全局副本 | 是否保留 `%USERPROFILE%\.gemini\config\skills\<id>`（保留则 `allow_global_duplicate: true`） | 保留 |

若需要的模型角色在 `models.yaml` 不存在，先停下告知用户，按手册第二节补模型后再继续。

## 2. 执行步骤（每步有门禁，失败即停并上报原文）

1. **放入工作区**：Skill 目录须位于 `<WORKSPACE_ROOT>\.agents\skills\<id>\`（从全局复制用 `Copy-Item -Recurse`，不删全局原件、不改其正文）。
2. **预览草稿 + 当场查冲突**（不写盘）：
   ```powershell
   python scripts\sop_add_skill.py .agents/skills/<id> --role <role> --after <S1> --before <S2> [--parallel-with <X>] --done-when "<产物>" --uses-models <角色>
   ```
   把打印的 YAML 草稿与冲突结果原样给用户看。
3. **处理冲突**（只改 `sop/registry.yaml`，不改其他 Skill 正文）：
   - C01 全局同名 → 标 `allow_global_duplicate: true`，并保证两份字节一致；
   - C02 触发词重叠 → 在 `trigger_exemptions`（语义可区分）或 `trigger_priority`（谁优先）登记；
   - C04/C05 插槽或输入输出不通 → 修正 `insert` / `consumes` / `done_when`；
   - C07 正文出现具体模型名 → 确认是 CLI 示例等合理用法后，可用 `--update-baseline` 收入基线（须告知用户）。
4. **用户确认后写入**：同第 2 步命令末尾加 `--apply`。
5. **验收**：`python scripts\sop_lint.py` 必须 **0 error**；再跑 `python scripts\sop_lint.py --fix`，连跑两次，第二次 `git status` 应无新增改动；`python -m unittest discover -s tests -p "test_*.py"` 全过。
6. **提交**：`cd <WORKSPACE_ROOT>; git add -A; git commit -m "feat(sop): 接入 <id>"`（pre-commit 会再跑一次 lint）。
7. **发布（问用户要不要）**：`python scripts\sop_release.py --version <x.y> --dry-run` → 确认后去掉 `--dry-run`；保留全局副本的再加 `--sync-global`。

## 3. 禁止事项

- 严禁手改 `scripts\_sop_fallback.py`、任何 `SOP:BEGIN/END` 自动区块、已有发布包 `release\antigravity-skills-v4*\`。
- 严禁为消冲突去改主链 P1–P4 Skill 正文；新能力一律以插槽挂载。
- 严禁删除或重命名现有 Skill；严禁跳过 lint 或用 `--no-verify` 绕过 pre-commit。

## 4. 交付汇报格式

接入的 Skill 名与插槽位置 → registry 新增条目原文 → lint 结果（error/warning 数）→ 测试结果 → 提交哈希 → 是否已发布及版本号 → 遗留警告。
