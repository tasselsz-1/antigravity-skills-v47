# Skill-as-Code 全盘资产盘点报告（2026-12-06）

- 活跃 Skill 包：**36**（工作区 19 + 全局 17）
- 条件规则（`.agents/rules`）：**7** 份
- 活跃规范 Markdown 文档总计：**143** 份
- 未登记项：无 | 幽灵登记：无 | 待退役/已弃用：['ai-anime-series']

| Skill ID | Scope | Domain | Layer | Status | MD数 | hard_dep | soft_ref | flow_next | ADR锁 |
|---|---|---|---|---|---:|---:|---:|---:|---|
| `character-face-hair-reference` | workspace | reference | L4 | active | 3 | 0 | 0 | 0 | - |
| `character-scene-style` | workspace | video-recreation | L3 | active | 21 | 0 | 2 | 0 | ADR-0002 |
| `colab-ssh-rclone` | workspace | media-runners | L3 | active | 1 | 0 | 0 | 0 | ADR-0004 |
| `colab-video-translate` | workspace | media-runners | L3 | active | 1 | 1 | 1 | 0 | ADR-0003,ADR-0004 |
| `colab-voice-dubbing` | workspace | media-runners | L3 | active | 2 | 1 | 0 | 0 | ADR-0004 |
| `flow-image-runner` | workspace | media-runners | L3 | active | 1 | 0 | 0 | 0 | ADR-0002 |
| `flow-music-bgm` | workspace | media-runners | L3 | active | 2 | 0 | 1 | 0 | - |
| `flow-video-runner` | workspace | media-runners | L3 | active | 2 | 0 | 0 | 0 | - |
| `h3-chupian` | workspace | anime | L3 | active | 2 | 0 | 1 | 0 | ADR-0004 |
| `image-style-reference` | workspace | reference | L4 | active | 2 | 0 | 0 | 0 | - |
| `libtv-video-runner` | workspace | media-runners | L3 | active | 1 | 0 | 0 | 0 | - |
| `video-prompt-writer` | workspace | video-recreation | L3 | active | 4 | 1 | 0 | 0 | - |
| `video-recreation` | workspace | video-recreation | L2 | active | 13 | 1 | 5 | 0 | ADR-0001,ADR-0003,ADR-0004 |
| `video-recreation-ext-collab` | workspace | video-recreation | L3 | active | 5 | 1 | 3 | 0 | ADR-0001,ADR-0003 |
| `video-recreation-fix` | workspace | video-recreation | L3 | active | 2 | 1 | 2 | 0 | ADR-0002,ADR-0003 |
| `video-recreation-p1` | workspace | video-recreation | L3 | active | 7 | 2 | 4 | 1 | ADR-0001,ADR-0003 |
| `video-recreation-p2` | workspace | video-recreation | L3 | active | 4 | 1 | 3 | 1 | ADR-0002,ADR-0003,ADR-0004 |
| `video-recreation-p3` | workspace | video-recreation | L3 | active | 2 | 1 | 3 | 1 | ADR-0003,ADR-0004 |
| `video-recreation-p4` | workspace | video-recreation | L3 | active | 5 | 0 | 5 | 0 | ADR-0001,ADR-0003,ADR-0004 |
| `ai-anime-series` | global | anime | L3 | deprecated | 8 | 0 | 1 | 0 | - |
| `anime-b2-jimeng-video` | global | anime | L3 | active | 3 | 0 | 0 | 0 | - |
| `anime-pipeline` | global | anime | L2 | active | 1 | 0 | 7 | 0 | ADR-0002,ADR-0004 |
| `anime-s1-script` | global | anime | L3 | active | 7 | 1 | 0 | 1 | - |
| `anime-s2-character` | global | anime | L3 | active | 4 | 0 | 3 | 1 | ADR-0002 |
| `anime-s3-storyboard-jimeng` | global | anime | L3 | active | 4 | 1 | 1 | 2 | ADR-0002 |
| `anime-s4-jimeng-to-h3` | global | anime | L3 | active | 2 | 1 | 0 | 1 | - |
| `anime-s5-drive-upload` | global | anime | L3 | active | 2 | 0 | 1 | 1 | - |
| `anime-s6-colab-video` | global | anime | L3 | active | 2 | 2 | 1 | 0 | ADR-0004 |
| `codex-sol-commander` | global | infra | L2 | active | 5 | 0 | 0 | 0 | ADR-0003 |
| `handoff` | global | infra | L2 | active | 1 | 1 | 0 | 1 | - |
| `kids-science-script` | global | kids-science | L3 | active | 6 | 0 | 1 | 0 | - |
| `long-task-continuity` | global | infra | L2 | active | 7 | 2 | 0 | 0 | - |
| `resume` | global | infra | L2 | active | 1 | 1 | 0 | 0 | - |
| `sop-add-skill` | global | infra | L2 | active | 1 | 1 | 0 | 0 | - |
| `swarm-dispatch` | global | infra | L2 | active | 1 | 0 | 0 | 0 | ADR-0002 |
| `video-recreation-entry` | global | video-recreation | L2 | active | 1 | 1 | 0 | 0 | - |
