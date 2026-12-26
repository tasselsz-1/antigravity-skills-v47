# SOP 维护操作手册（新增 Skill / 模型变化 / 常量与状态变更）

> 本手册位于 `<WORKSPACE_ROOT>\.agents\skills\video-recreation\sop\ADD_SKILL.md`。
> 核心原则：**只改 `sop/*.yaml` 单一事实源，其余代码回退表、流程图、路由表与发布镜像一律靠命令行自动同步与校验。**

---

## 一、新增 Skill 的 5 个步骤（以 `flow-music-bgm` 为例）

适用于向视频复刻 SOP 挂载新的扩展 Skill（`role: extension`）或执行器/参考库。**主链仅保留 P1–P4 四个固定插槽，新能力一律通过 `insert` 挂载，不改主链 Skill 正文。**

### Step 1：把 Skill 放进工作区 `.agents/skills/`
将新 Skill 目录放入 `<WORKSPACE_ROOT>\.agents\skills\<skill-id>\`（确保包含标准 YAML frontmatter 的 `SKILL.md`）。
```powershell
# 示例：从全局目录复制 flow-music-bgm 到工作区（全局副本可保留，靠 C01 SHA 检查防漂移）
Copy-Item -Recurse %USERPROFILE%\.gemini\config\skills\flow-music-bgm <WORKSPACE_ROOT>\.agents\skills\flow-music-bgm
```

### Step 2：运行 `sop_add_skill.py` 生成条目草稿并当场查冲突
```powershell
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_add_skill.py `
  .agents/skills/flow-music-bgm `
  --role extension `
  --after P3_DELIVERY_VERIFY `
  --before P4B_MASTER_VERIFY `
  --parallel-with P4A `
  --done-when "分集/{ep}/bgm/bgm_manifest.md" `
  --uses-models music.bgm
```
脚本会自动解析 `SKILL.md` 名称、描述、引号触发词与提及模型，打印 YAML 草稿并**当场跑 `sop_lint.py`**：
- 若全局存在同名副本且尚未声明 `allow_global_duplicate: true` → 当场报 **C01**；
- 若触发词与其他 Skill 重叠且未在 `trigger_exemptions` / `trigger_priority` 登记 → 当场报 **C02**；
- 若 `consumes` 未命中任何上游 `produces` 或时序倒挂 → 当场报 **C04**；
- 若 `insert.after`/`before` 不存在或缺少 `done_when` → 当场报 **C05**；
- 若正文新引入具体模型名 → 当场报 **C07** 新增警告（不被历史基线淹没）。

### Step 3：补齐条目字段写入 `sop/registry.yaml` 并修清全部 Error
确认插槽与输入输出后，可加 `--apply` 写入（或按草稿手工补全字段）：
- `insert`: `{after: P3_DELIVERY_VERIFY, before: P4B_MASTER_VERIFY, optional: true, parallel_with: P4A}`
- `done_when`: `["分集/{ep}/bgm/bgm_manifest.md"]`（状态机靠它判断是否继续提示 `extension_hints`）
- `consumes`: 对齐上游真实 `produces`（如 `中间文件/在制工作区/{ep}/原始生成视频/segment_*.mp4`）
- `produces`: `["分集/{ep}/bgm/*.wav", "分集/{ep}/bgm/bgm_manifest.md"]`
- `uses_models`: `[music.bgm]`（只写 `models.yaml` 中的角色名）
- 若需保留全局副本防误删，显式标注 `allow_global_duplicate: true`（由 C01 监控两份 SHA 一致性）。

运行冲突检查确保 **0 error**：
```powershell
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py
```

### Step 4：运行 `sop_lint.py --fix` 自动刷新流程图、路由表与回退模块
```powershell
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py --fix
```
命令会自动把新扩展节点写入 `AGENTS.md` 和 `video-recreation/SKILL.md` 的 Mermaid 流程图与触发词路由表（自动区块外正文一字不改）。连续跑两次 `--fix` 第二次应无任何改动。

### Step 5：运行 `sop_release.py` 走完整测试、升级版本并刷新发布镜像
```powershell
# 先 --dry-run 预览步骤链，确认无误再正式发布
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_release.py --version 4.9 --dry-run
python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_release.py --version 4.9
```
如需把已标记 `allow_global_duplicate: true` 的工作区 Skill 同步回全局目录，仅在显式需要时追加 `--sync-global`。

---

## 二、模型变化操作手册（只改 `sop/models.yaml` 一处）

### 1. 新增模型
1. 打开 `sop/models.yaml`，在 `models:` 下新增模型条目（填写 `family`、`label`、`aliases`、`durations_s`、`r2v_max_refs`、`est_credits`、`default_max_credits`、`native_speech`、`source` 等真实字段；若文档无确切 ID 标 `unverified: true`，严禁编造）。
2. 如需设为某业务角色的主力或备选，修改 `roles.<角色>.use` 或 `roles.<角色>.fallback`。
3. 运行：
   ```powershell
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py --fix
   ```
   自动同步更新 `scripts/_sop_fallback.py`（含最新 YAML SHA）与文档模型能力表。

### 2. 标注模型退役或彻底下架
- **计划退役（到期自动硬拦截）**：在 `sop/models.yaml` 的目标模型条目设置 `sunset: "YYYY-MM-DD"`（如全局 Flow 退役线调整，同步更新顶层 `flow_sunset_date` 与 `sop/facts.yaml` 的 `flow_sunset_date`）。提前 `sunset_warn_days`（默认 7 天）lint 会报 C06 警告，到期当日 `v41_batch_guards.py` 自动硬阻断。
- **彻底下架（禁在任何文档/脚本出现）**：将模型名加入 `models.yaml` 顶层的 `retired_models` 列表（C07 命中非否定语境直接报 Error）。
- 改完立即运行：`python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py --fix`。

### 3. 模型能力变化（时长、参考图数、积分预算、别名）
- 直接修改 `sop/models.yaml` 对应模型下的 `durations_s` / `extend_increment_s` / `r2v_max_refs` / `ingredients_max_refs_8s` / `est_credits` / `default_max_credits` / `aliases` / `match_patterns`。
- 运行：
  ```powershell
  python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py --fix
  python -m unittest discover -s <WORKSPACE_ROOT>\.agents\skills\video-recreation\tests -p "test_*.py" -v
  ```
  切勿手动编辑 `scripts/_sop_fallback.py`（C12 会检测 SHA 与正文漂移并直接报 Error）。

---

## 三、新增常量或新增状态的处理方式

### 1. 新增或调整 SOP 常量（阈值、配额、交付规格、版本号）
1. 修改 `sop/facts.yaml`：
   - 调整版本号：只改 `sop_version`（推荐使用 `sop_release.py --version X.Y` 自动同步 `facts.yaml` 与 `registry.yaml`）。
   - 新增/修改阈值常量：在 `facts:` 下新增 `<key>: {value: ..., source: "..."}`。
2. 业务脚本通过 `sop_registry.get_fact("<key>", _FB_VALUE)` 读取，回退值统一从 `_sop_fallback.FACTS` 导入。
3. 运行 `python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py --fix`，自动把新常量写入 `_sop_fallback.py` 与各棒文档自动区块。

### 2. 新增状态（仅当主链状态机确有新增，一般新能力优先用 `extension` 而非改状态机）
1. 先在 `batch_ops.py` / `v41_batch_guards.py` 的状态机中实现新状态字面量。
2. 在 `sop/registry.yaml` 同步更新三处：
   - `states:`：追加新状态名（供 C09 校验代码/文档/索引三方一致）；
   - `stages[].enters_on:`：将新状态归入所属阶段（`P1`–`P4`）；
   - `state_order:`：把新状态插入正确的主链判定顺序（供 C04 时序与 `extension` 窗口判定使用）。
3. 运行：
   ```powershell
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py --fix
   python <WORKSPACE_ROOT>\.agents\skills\video-recreation\scripts\sop_lint.py
   ```
   确认 C09（状态枚举一致）、C11（自动区块漂移）、C12（回退常量同步）均为 0 Error，最后运行全量单测与回归测试。
