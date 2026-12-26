"""复刻 SOP 冲突与一致性检查器（10 项静态检查，支持文本 / --json / --markdown 输出）。

仅依赖 Python 标准库 + PyYAML（经 sop_registry.py 加载）。
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import fnmatch
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sop_autofix as autofix  # noqa: E402
import sop_registry as reg  # noqa: E402

CHECK_META: list[tuple[str, str]] = [
    ("C01", "重名/双份副本"),
    ("C02", "触发词撞车"),
    ("C03", "产物路径打架"),
    ("C04", "输入断供"),
    ("C05", "插槽非法/成环"),
    ("C06", "模型引用"),
    ("C07", "硬编码模型名"),
    ("C08", "禁用词"),
    ("C09", "状态枚举一致"),
    ("C10", "断链/未登记"),
    ("C11", "自动区块漂移"),
    ("C12", "回退常量同步"),
    ("C13", "分流矩阵一致"),
]
CHECK_NAMES: dict[str, str] = dict(CHECK_META)
STATE_TOKEN_RE = re.compile(
    r"\b(?:P[1-4][AB]?_[A-Z][A-Z0-9_]+|W[1-4]_[A-Z][A-Z0-9_]+|WAIT_HUMAN_[A-Z][A-Z0-9_]+|ALL_DONE)\b"
)
AUTO_BLOCK_BEGIN_RE = re.compile(r"<!--\s*SOP:BEGIN\b[^>]*-->")
AUTO_BLOCK_END_RE = re.compile(r"<!--\s*SOP:END\s*-->")


@dataclasses.dataclass
class Finding:
    code: str
    severity: str  # "error" | "warning" | "info"
    message: str
    file: str = ""
    line: int | None = None
    suggestion: str = ""
    details: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": CHECK_NAMES.get(self.code, self.code),
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "message": self.message,
            "suggestion": self.suggestion,
            "details": self.details,
        }


@dataclasses.dataclass
class LintContext:
    workspace_root: Path
    sop_dir: Path
    global_skills_dir: Path
    release_dir: Path | None
    as_of: date
    registry: dict[str, Any]
    models: dict[str, Any]
    facts: dict[str, Any]
    deprecated: dict[str, Any]
    findings: list[Finding] = dataclasses.field(default_factory=list)
    channels: dict[str, Any] = dataclasses.field(default_factory=dict)

    def add(
        self,
        code: str,
        severity: str,
        message: str,
        file: str = "",
        line: int | None = None,
        suggestion: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.findings.append(
            Finding(
                code=code,
                severity=severity,
                message=message,
                file=file,
                line=line,
                suggestion=suggestion,
                details=details or {},
            )
        )


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path).replace("\\", "/")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _match_glob(rel_posix: str, pattern: str) -> bool:
    pat = pattern.replace("\\", "/").lstrip("./")
    rel = rel_posix.replace("\\", "/").lstrip("./")
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        return rel == prefix or rel.startswith(prefix + "/")
    if "**/" in pat:
        parts = pat.split("**/", 1)
        if not parts[0]:
            return fnmatch.fnmatch(rel, parts[1]) or fnmatch.fnmatch(rel, "*/" + parts[1])
        return rel.startswith(parts[0]) and (
            fnmatch.fnmatch(rel[len(parts[0]):], parts[1])
            or fnmatch.fnmatch(rel[len(parts[0]):], "*/" + parts[1])
        )
    return fnmatch.fnmatch(rel, pat)


def _matches_any_glob(rel_posix: str, patterns: list[str]) -> bool:
    return any(_match_glob(rel_posix, p) for p in patterns)


def _strip_auto_blocks(text: str) -> str:
    """将 <!-- SOP:BEGIN ... --> 与 <!-- SOP:END --> 之间置空行，保持行号不变。"""
    out: list[str] = []
    in_block = False
    for line in text.splitlines():
        if AUTO_BLOCK_BEGIN_RE.search(line):
            in_block = True
            out.append("")
            continue
        if in_block:
            out.append("")
            if AUTO_BLOCK_END_RE.search(line):
                in_block = False
            continue
        out.append(line)
    return "\n".join(out)


def _strip_md_code(text: str) -> str:
    """剥离围栏代码块与行内代码，保持换行数不变以便准确定位行号。"""
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if not in_fence and (stripped.startswith("```") or stripped.startswith("~~~")):
            in_fence = True
            fence_char = stripped[:3]
            out_lines.append("")
            continue
        if in_fence:
            if stripped.startswith(fence_char):
                in_fence = False
            out_lines.append("")
            continue
        out_lines.append(re.sub(r"`[^`\n]+`", " ", line))
    return "\n".join(out_lines)


def check_c01_duplicates(ctx: LintContext) -> None:
    """C01: 重名 / 双份副本（索引重名、工作区与全局重名、release SHA 不一致）。"""
    skills = ctx.registry.get("skills") or []
    seen_ids: set[str] = set()
    for sk in skills:
        sid = str(sk.get("id") or "")
        if sid in seen_ids:
            ctx.add("C01", "error", f"registry.yaml 中 Skill id 重复: {sid}", file=_rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root))
        seen_ids.add(sid)

    ws_skills_dir = ctx.workspace_root / ".agents" / "skills"
    if ws_skills_dir.is_dir() and ctx.global_skills_dir.is_dir():
        skill_by_id = {str(s.get("id")): s for s in skills}
        global_names = {p.name for p in ctx.global_skills_dir.iterdir() if p.is_dir()}
        for p in sorted(ws_skills_dir.iterdir()):
            if p.is_dir() and p.name in global_names:
                sk = skill_by_id.get(p.name) or {}
                if sk.get("allow_global_duplicate"):
                    g_dir = ctx.global_skills_dir / p.name
                    ws_files = {
                        _rel_posix(f, p): f
                        for f in sorted(p.rglob("*"))
                        if f.is_file() and "__pycache__" not in f.parts and ".git" not in f.parts and f.suffix != ".pyc"
                    }
                    gl_files = {
                        _rel_posix(f, g_dir): f
                        for f in sorted(g_dir.rglob("*"))
                        if f.is_file() and "__pycache__" not in f.parts and ".git" not in f.parts and f.suffix != ".pyc"
                    }
                    drifts: list[str] = []
                    for rel_k in sorted(set(ws_files) | set(gl_files)):
                        if rel_k not in gl_files:
                            drifts.append(f"全局缺失:{rel_k}")
                        elif rel_k not in ws_files:
                            drifts.append(f"工作区缺失:{rel_k}")
                        elif _sha256(ws_files[rel_k]) != _sha256(gl_files[rel_k]):
                            drifts.append(f"SHA不一致:{rel_k}")
                    if drifts:
                        sample = "；".join(drifts[:5]) + (f"（等共 {len(drifts)} 处）" if len(drifts) > 5 else "")
                        ctx.add(
                            "C01",
                            "warning",
                            f"豁免双份副本 {p.name} 工作区与全局 SHA/文件存在漂移（{len(drifts)} 处）: {sample}",
                            file=_rel_posix(p, ctx.workspace_root),
                            suggestion="同步工作区与全局副本保持 SHA 一致，防止版本漂移",
                        )
                    continue
                sev = "error" if sk.get("scope") == "sop" else "warning"
                ctx.add(
                    "C01",
                    sev,
                    f"工作区与全局目录存在同名 Skill 双份副本: {p.name}（scope={sk.get('scope', 'unknown')}）",
                    file=_rel_posix(p, ctx.workspace_root),
                    suggestion="统一保留单一事实源，或在 registry.yaml 显式声明 allow_global_duplicate: true",
                )

    rel_dir = ctx.release_dir
    if rel_dir is None or not rel_dir.is_dir():
        return
    # 对比 AGENTS.md 与所有 scope=sop 的 Skill 文件 SHA
    compare_targets: list[Path] = []
    agents_md = ctx.workspace_root / "AGENTS.md"
    if agents_md.is_file():
        compare_targets.append(agents_md)
    for sk in skills:
        if sk.get("scope") != "sop" or str(sk.get("path") or "").startswith("global:"):
            continue
        sk_path = reg.resolve_skill_path(sk, ctx.workspace_root, ctx.global_skills_dir)
        if sk_path.is_dir():
            for f in sorted(sk_path.rglob("*")):
                if not f.is_file():
                    continue
                rel_p = _rel_posix(f, ctx.workspace_root)
                if "__pycache__" in f.parts or f.suffix == ".pyc" or "/tests/" in rel_p:
                    continue
                compare_targets.append(f)
    for src in compare_targets:
        rel_p = _rel_posix(src, ctx.workspace_root)
        dst = rel_dir / rel_p
        if not dst.is_file():
            ctx.add("C01", "warning", f"release 镜像缺少工作区文件: {rel_p}", file=rel_p, suggestion="P4 运行 sop_release.py 同步 release 镜像")
        elif _sha256(src) != _sha256(dst):
            ctx.add("C01", "warning", f"release 镜像与工作区 SHA-256 不一致: {rel_p}", file=rel_p, suggestion="P4 运行 sop_release.py 重新同步并刷新 SHA 清单")


def _is_trigger_exempt(
    id_a: str,
    id_b: str,
    trig_a: str,
    trig_b: str,
    exemptions: list[dict[str, Any]],
) -> bool:
    pair = {id_a, id_b}
    ta, tb = trig_a.strip().lower(), trig_b.strip().lower()
    for ex in exemptions:
        ex_skills = set(str(s) for s in (ex.get("skills") or []))
        if not pair.issubset(ex_skills):
            continue
        ex_trigs = {str(t).strip().lower() for t in (ex.get("triggers") or [])}
        if not ex_trigs or ta in ex_trigs or tb in ex_trigs:
            return True
    return False


def check_c02_triggers(ctx: LintContext) -> None:
    """C02: 触发词撞车（精确重叠与跨 Skill 子串重叠，遵循 trigger_priority 与 trigger_exemptions）。"""
    active = [s for s in (ctx.registry.get("skills") or []) if s.get("status", "active") == "active"]
    exemptions = ctx.registry.get("trigger_exemptions") or []
    entries: list[tuple[str, str, str, int]] = []
    for sk in active:
        sid = str(sk.get("id") or "")
        prio = int(sk.get("trigger_priority", 0))
        for t in sk.get("triggers") or []:
            raw = str(t).strip()
            if raw:
                entries.append((sid, raw, raw.lower(), prio))

    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    seen_pairs: set[tuple[str, str, str, str]] = set()
    for i in range(len(entries)):
        id_a, raw_a, low_a, pr_a = entries[i]
        for j in range(i + 1, len(entries)):
            id_b, raw_b, low_b, pr_b = entries[j]
            if id_a == id_b:
                continue
            key = (min(id_a, id_b), max(id_a, id_b), min(low_a, low_b), max(low_a, low_b))
            if key in seen_pairs:
                continue
            if low_a == low_b:
                seen_pairs.add(key)
                if pr_a != pr_b or _is_trigger_exempt(id_a, id_b, raw_a, raw_b, exemptions):
                    continue
                ctx.add(
                    "C02",
                    "error",
                    f"触发词精确撞车: {id_a} 与 {id_b} 共用「{raw_a}」（同优先级 {pr_a} 且未登记豁免）",
                    file=reg_rel,
                    suggestion="修改触发词，或在 registry.yaml 显式配置 trigger_priority / trigger_exemptions",
                )
            elif len(low_a) >= 2 and len(low_b) >= 2 and (low_a in low_b or low_b in low_a):
                if re.fullmatch(r"p[1-4]", low_a) or re.fullmatch(r"p[1-4]", low_b):
                    continue
                seen_pairs.add(key)
                if pr_a != pr_b or _is_trigger_exempt(id_a, id_b, raw_a, raw_b, exemptions):
                    continue
                ctx.add(
                    "C02",
                    "warning",
                    f"触发词包含重叠: {id_a}「{raw_a}」与 {id_b}「{raw_b}」存在子串撞车",
                    file=reg_rel,
                    suggestion="确认是否需改词，或在 registry.yaml 登记 trigger_priority / trigger_exemptions",
                )


def check_c03_produces_overlap(ctx: LintContext) -> None:
    """C03: 产物路径打架（不同 active Skill 的 produces 重叠）。"""
    active = [s for s in (ctx.registry.get("skills") or []) if s.get("status", "active") == "active"]
    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    owners: dict[str, list[str]] = {}
    for sk in active:
        sid = str(sk.get("id") or "")
        if sk.get("allow_shared_produces"):
            continue
        for p in sk.get("produces") or []:
            norm = str(p).replace("\\", "/").strip().rstrip("/")
            owners.setdefault(norm, []).append(sid)
    for norm, sids in owners.items():
        if len(sids) > 1:
            ctx.add(
                "C03",
                "error",
                f"产物路径打架: {', '.join(sids)} 同时声明产出「{norm}」",
                file=reg_rel,
                suggestion="明确唯一产出者，或分离输出目录避免覆盖冲突",
            )


def _artifact_matches(consume_pat: str, produce_pat: str) -> bool:
    c = consume_pat.replace("\\", "/").strip().rstrip("/").replace("{ep}", "EP01")
    p = produce_pat.replace("\\", "/").strip().rstrip("/").replace("{ep}", "EP01")
    if c == p:
        return True
    return fnmatch.fnmatch(c, p) or fnmatch.fnmatch(p, c)


def _skill_stage_bounds(ctx: LintContext) -> tuple[dict[str, float], dict[str, float]]:
    """计算每个 Skill 的产出序位与消费允许上限（基于 state_order 索引）。"""
    order = [str(s) for s in (ctx.registry.get("state_order") or ctx.registry.get("states") or [])]
    idx_of = {s: i for i, s in enumerate(order)}
    stage_min: dict[str, float] = {}
    stage_max: dict[str, float] = {}
    for st in ctx.registry.get("stages") or []:
        sid = str(st.get("id") or "")
        idxs = [idx_of[s] for s in (st.get("enters_on") or []) if s in idx_of]
        if idxs:
            stage_min[sid] = float(min(idxs))
            stage_max[sid] = float(max(idxs))

    prod_pos: dict[str, float] = {}
    cons_cap: dict[str, float] = {}
    for sk in ctx.registry.get("skills") or []:
        sid = str(sk.get("id") or "")
        role = str(sk.get("role") or "")
        stage = str(sk.get("stage") or "")
        if role == "extension":
            ins = sk.get("insert") or {}
            a = idx_of.get(str(ins.get("after") or ""), 0)
            b = idx_of.get(str(ins.get("before") or ""), len(order))
            prod_pos[sid] = (a + b) / 2.0
            cons_cap[sid] = float(b) - 0.1
        elif stage in stage_max:
            if role == "runner":
                prod_pos[sid] = stage_min[stage] - 0.5
                cons_cap[sid] = stage_max[stage]
            else:
                prod_pos[sid] = stage_max[stage]
                cons_cap[sid] = stage_max[stage]
        else:
            prod_pos[sid] = float(len(order))
            cons_cap[sid] = float(len(order))
    return prod_pos, cons_cap


def check_c04_consumes_chain(ctx: LintContext) -> None:
    """C04: 输入断供（consumes 无任何上游 produces，或上游排在下游之后）。"""
    active = [s for s in (ctx.registry.get("skills") or []) if s.get("status", "active") == "active"]
    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    prod_pos, cons_cap = _skill_stage_bounds(ctx)
    all_producers: list[tuple[str, str]] = [
        (str(sk.get("id") or ""), str(p))
        for sk in active
        for p in (sk.get("produces") or [])
    ]
    for sk in active:
        cid = str(sk.get("id") or "")
        for c_pat in sk.get("consumes") or []:
            c_str = str(c_pat)
            matched = [pid for pid, p_pat in all_producers if pid != cid and _artifact_matches(c_str, p_pat)]
            if not matched:
                ctx.add(
                    "C04",
                    "error",
                    f"输入断供: {cid} 消费「{c_str}」，但没有任何上游 Skill 在 produces 中声明产出",
                    file=reg_rel,
                    suggestion="在上游 Skill 补齐 produces，或修正 consumes 路径模板",
                )
                continue
            if not any(prod_pos.get(pid, 999.0) <= cons_cap.get(cid, 0.0) for pid in matched):
                ctx.add(
                    "C04",
                    "error",
                    f"输入时序倒挂: {cid} 消费「{c_str}」，但产出者 {', '.join(matched)} 排在它之后",
                    file=reg_rel,
                    suggestion="调整阶段顺序、extension 的 insert.after/before，或核对产出归属",
                )


def check_c05_slots_and_cycles(ctx: LintContext) -> None:
    """C05: 插槽非法 / 依赖成环（insert.after/before 校验、calls 存在性、图成环检测）。"""
    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    states = [str(s) for s in (ctx.registry.get("states") or [])]
    states_set = set(states)
    order = [str(s) for s in (ctx.registry.get("state_order") or states)]
    idx_of = {s: i for i, s in enumerate(order)}

    for st in ctx.registry.get("stages") or []:
        st_id = str(st.get("id") or "")
        for s in st.get("enters_on") or []:
            if str(s) not in states_set:
                ctx.add("C05", "error", f"stage {st_id} 的 enters_on 引用了未定义状态: {s}", file=reg_rel)

    skills = ctx.registry.get("skills") or []
    skill_ids = {str(s.get("id") or "") for s in skills}
    adj: dict[str, set[str]] = {sid: set() for sid in skill_ids}

    for sk in skills:
        sid = str(sk.get("id") or "")
        for target in sk.get("calls") or []:
            t = str(target)
            if t not in skill_ids:
                ctx.add("C05", "error", f"{sid} 的 calls 引用了未登记 Skill: {t}", file=reg_rel)
            elif t != sid:
                adj[sid].add(t)
        if sk.get("role") == "extension":
            ins = sk.get("insert")
            if not isinstance(ins, dict) or not ins.get("after"):
                ctx.add("C05", "error", f"extension {sid} 缺少 insert.after 定义", file=reg_rel)
            else:
                after_s = str(ins.get("after") or "")
                before_s = str(ins.get("before") or "")
                if after_s not in states_set:
                    ctx.add("C05", "error", f"extension {sid} 的 insert.after 指向不存在状态: {after_s}", file=reg_rel)
                if before_s and before_s not in states_set:
                    ctx.add("C05", "error", f"extension {sid} 的 insert.before 指向不存在状态: {before_s}", file=reg_rel)
                if after_s in idx_of and before_s in idx_of and idx_of[after_s] >= idx_of[before_s]:
                    ctx.add("C05", "error", f"extension {sid} 插槽逆序: after({after_s}) >= before({before_s})", file=reg_rel)
            if not (sk.get("done_when") or []):
                ctx.add("C05", "error", f"extension {sid} 缺少 done_when 完成判据", file=reg_rel)

    # 仅检测 calls 依赖环 + produces->consumes 独立成环（避免 p4 calls runner 且 consumes runner 误报双向边）
    color: dict[str, int] = {sid: 0 for sid in skill_ids}

    def _dfs(node: str, path: list[str]) -> None:
        color[node] = 1
        for nxt in sorted(adj.get(node, ())):
            if color[nxt] == 1:
                cyc = " -> ".join(path[path.index(nxt):] + [nxt])
                ctx.add("C05", "error", f"Skill 调用链出现环: {cyc}", file=reg_rel)
            elif color[nxt] == 0:
                _dfs(nxt, path + [nxt])
        color[node] = 2

    for sid in sorted(skill_ids):
        if color[sid] == 0:
            _dfs(sid, [sid])


def check_c06_models(ctx: LintContext) -> None:
    """C06: 模型引用校验（角色存在性、模型存在性、绑定模型已退役或 7 天内退役）。"""
    models_rel = _rel_posix(ctx.sop_dir / "models.yaml", ctx.workspace_root)
    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    roles = ctx.models.get("roles") or {}
    models = ctx.models.get("models") or {}
    warn_days = int(ctx.models.get("sunset_warn_days", 7))

    for sk in ctx.registry.get("skills") or []:
        if sk.get("status", "active") != "active":
            continue
        sid = str(sk.get("id") or "")
        for r in sk.get("uses_models") or []:
            if str(r) not in roles:
                ctx.add("C06", "error", f"Skill {sid} 引用了未登记的模型角色: {r}", file=reg_rel, suggestion="在 models.yaml 的 roles 中补齐该角色")

    for role_name, spec in roles.items():
        if not isinstance(spec, dict):
            continue
        use_id = str(spec.get("use") or "")
        fallbacks = [str(f) for f in (spec.get("fallback") or [])]
        for ref_kind, mid in [("use", use_id)] + [("fallback", fb) for fb in fallbacks]:
            if mid not in models:
                ctx.add("C06", "error", f"角色 {role_name}.{ref_kind} 指向未登记模型: {mid}", file=models_rel)
                continue
            sunset_raw = (models[mid] or {}).get("sunset")
            if not sunset_raw:
                continue
            try:
                sunset_dt = date.fromisoformat(str(sunset_raw))
            except ValueError:
                ctx.add("C06", "error", f"模型 {mid} 的 sunset 日期格式非法: {sunset_raw}", file=models_rel)
                continue
            delta = (sunset_dt - ctx.as_of).days
            if delta <= 0:
                sev = "error" if ref_kind == "use" else "warning"
                ctx.add("C06", sev, f"角色 {role_name}.{ref_kind} 绑定模型 {mid} 已于 {sunset_raw} 退役（基准日 {ctx.as_of.isoformat()}）", file=models_rel, suggestion="将 roles 中的模型切换至现役替代模型")
            elif delta <= warn_days:
                ctx.add("C06", "warning", f"角色 {role_name}.{ref_kind} 绑定模型 {mid} 将在 {delta} 天后（{sunset_raw}）退役", file=models_rel, suggestion="提前切换 roles 绑定或准备 fallback")


def check_c07_hardcoded_models(ctx: LintContext) -> None:
    """C07: 硬编码模型名（在 models.yaml 与白名单之外直接写具体模型名或已下架模型）。"""
    whitelist = [str(p) for p in (ctx.models.get("hardcode_whitelist") or [])]
    models = ctx.models.get("models") or {}
    roles = ctx.models.get("roles") or {}
    retired = [str(m) for m in (ctx.models.get("retired_models") or [])]

    model_to_roles: dict[str, list[str]] = {}
    for rname, spec in roles.items():
        if isinstance(spec, dict) and spec.get("use"):
            model_to_roles.setdefault(str(spec["use"]), []).append(str(rname))

    # 组装具体模型匹配表：canonical ID + label（去重）
    token_specs: list[tuple[str, re.Pattern[str], str]] = []
    for mid, cfg in models.items():
        if not isinstance(cfg, dict):
            continue
        cands = [str(mid)]
        if cfg.get("label"):
            cands.append(str(cfg["label"]))
        role_hint = ", ".join(model_to_roles.get(str(mid), [])) or "models.yaml 角色"
        pats = [re.escape(c) for c in dict.fromkeys(cands) if len(c) >= 5]
        if pats:
            rx = re.compile(r"(?<![A-Za-z0-9_\-])(?:" + "|".join(pats) + r")(?![A-Za-z0-9_\-])", re.IGNORECASE)
            token_specs.append((str(mid), rx, role_hint))

    retired_rx = (
        re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(r) for r in retired) + r")(?![A-Za-z0-9_])", re.IGNORECASE)
        if retired
        else None
    )
    neg_rx = re.compile(r"下架|退役|严禁|禁用|停用|_DEPRECATED|deprecated", re.IGNORECASE)

    scan_files: list[Path] = []
    agents_md = ctx.workspace_root / "AGENTS.md"
    if agents_md.is_file():
        scan_files.append(agents_md)
    for sk in ctx.registry.get("skills") or []:
        if sk.get("scope") != "sop" or str(sk.get("path") or "").startswith("global:"):
            continue
        sk_dir = reg.resolve_skill_path(sk, ctx.workspace_root, ctx.global_skills_dir)
        if sk_dir.is_dir():
            for f in sorted(sk_dir.rglob("*")):
                if f.is_file() and f.suffix.lower() in (".md", ".py") and "__pycache__" not in f.parts:
                    scan_files.append(f)

    for fpath in scan_files:
        rel_p = _rel_posix(fpath, ctx.workspace_root)
        if _matches_any_glob(rel_p, whitelist):
            continue
        try:
            raw = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = _strip_auto_blocks(raw) if fpath.suffix.lower() == ".md" else raw
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            if retired_rx and retired_rx.search(line) and not neg_rx.search(line):
                m = retired_rx.search(line)
                ctx.add("C07", "error", f"命中已下架模型名「{m.group(0)}」", file=rel_p, line=lineno, suggestion="替换为 models.yaml 中的现役图像模型角色")
            for mid, rx, role_hint in token_specs:
                m = rx.search(line)
                if m:
                    ctx.add("C07", "warning", f"硬编码具体模型名「{m.group(0)}」（对应 {mid}）", file=rel_p, line=lineno, suggestion=f"建议改用角色 {role_hint} 或迁入自动区块")
                    break


def _collect_glob_files(ws: Path, globs: list[str], exclude_globs: list[str]) -> list[Path]:
    found: dict[Path, None] = {}
    for g in globs:
        for p in sorted(ws.glob(g)):
            if not p.is_file():
                continue
            rel = _rel_posix(p, ws)
            if exclude_globs and _matches_any_glob(rel, exclude_globs):
                continue
            found[p.resolve()] = None
    return list(found.keys())


def check_c08_deprecated(ctx: LintContext) -> None:
    """C08: 禁用词检查（deprecated.yaml -> 文件:行号 + 替换建议）。"""
    scan_globs = [str(g) for g in (ctx.deprecated.get("scan_globs") or ["AGENTS.md", ".agents/skills/**/*.md"])]
    excl_globs = [str(g) for g in (ctx.deprecated.get("exclude_globs") or [".agents/skills/video-recreation/sop/**"])]
    terms = ctx.deprecated.get("terms") or []
    compiled: list[tuple[str, re.Pattern[str], re.Pattern[str] | None, str, str]] = []
    for t in terms:
        if not isinstance(t, dict) or not t.get("pattern"):
            continue
        tid = str(t.get("id") or t["pattern"])
        pat = re.compile(str(t["pattern"]), re.IGNORECASE)
        allow_raw = str(t.get("allow_context") or "").strip()
        allow_rx = re.compile(allow_raw, re.IGNORECASE) if allow_raw else None
        compiled.append((tid, pat, allow_rx, str(t.get("replace") or ""), str(t.get("severity") or "error")))

    for fpath in _collect_glob_files(ctx.workspace_root, scan_globs, excl_globs):
        rel_p = _rel_posix(fpath, ctx.workspace_root)
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for tid, pat, allow_rx, repl, sev in compiled:
                m = pat.search(line)
                if m and not (allow_rx and allow_rx.search(line)):
                    ctx.add(
                        "C08",
                        sev,
                        f"命中禁用词 [{tid}]「{m.group(0)}」",
                        file=rel_p,
                        line=lineno,
                        suggestion=f"替换为: {repl}" if repl else "请按最新规范修订",
                    )


def _extract_func_body(py_file: Path, func_name: str) -> str:
    if not py_file.is_file():
        return ""
    lines = py_file.read_text(encoding="utf-8", errors="replace").splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.startswith(f"def {func_name}("):
            start = idx
            break
    if start is None:
        return ""
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        if re.match(r"^(?:def |class )", lines[idx]):
            end = idx
            break
    return "\n".join(lines[start:end])


_STATE_MACHINE_FUNC_RE = re.compile(
    r"^(?:compute_phase_status|evaluate_post_p2_phase_status|resolve_phase_status|compute_next_stage|.*_state_machine.*)$"
)
_STATE_MACHINE_SKIP_FILES = {"_sop_fallback.py"}


def _extract_state_tokens_from_ast_node(node: ast.AST) -> set[str]:
    tokens: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            val = sub.value.strip()
            if STATE_TOKEN_RE.fullmatch(val):
                tokens.add(val)
    return tokens


def _collect_state_machine_code_tokens(scripts_dir: Path, registry: dict[str, Any]) -> tuple[set[str], list[Path]]:
    """按 registry.yaml 可选声明或真实实现函数/状态机模块扫描代码状态枚举，不再写死仅扫两个函数名。"""
    tokens: set[str] = set()
    scanned_files: list[Path] = []
    lit_rx = re.compile(r"""["'](""" + STATE_TOKEN_RE.pattern + r""")["']""")

    if not scripts_dir.is_dir():
        return tokens, scanned_files

    explicit_sources = registry.get("state_machine_sources")
    targets: list[tuple[Path, list[str] | None]] = []
    if isinstance(explicit_sources, list) and explicit_sources:
        for item in explicit_sources:
            if isinstance(item, str):
                p = scripts_dir / item
                if p.is_file():
                    targets.append((p, None))
            elif isinstance(item, dict) and item.get("file"):
                p = scripts_dir / str(item["file"])
                if p.is_file():
                    fns = item.get("functions")
                    fn_list = [str(x) for x in fns] if isinstance(fns, list) and fns else None
                    targets.append((p, fn_list))
    else:
        for py_file in sorted(scripts_dir.glob("*.py")):
            name = py_file.name
            if (
                name in _STATE_MACHINE_SKIP_FILES
                or name.startswith("test_")
                or name.startswith("run_")
                or name.startswith("sop_")
            ):
                continue
            if "state_machine" in name or "phase_status" in name:
                targets.append((py_file, None))
            elif name in ("batch_ops.py", "v41_batch_guards.py"):
                targets.append((py_file, None))

    for py_file, explicit_fns in targets:
        try:
            src_text = py_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        is_dedicated_module = ("state_machine" in py_file.name or "phase_status" in py_file.name)
        matched_in_file = False
        try:
            tree = ast.parse(src_text, filename=str(py_file))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if explicit_fns is not None:
                        take = node.name in explicit_fns
                    elif is_dedicated_module:
                        take = True
                    else:
                        take = bool(_STATE_MACHINE_FUNC_RE.match(node.name))
                    if take:
                        matched_in_file = True
                        tokens.update(_extract_state_tokens_from_ast_node(node))
        except SyntaxError:
            fn_names = explicit_fns or ["compute_phase_status", "evaluate_post_p2_phase_status"]
            for fn_name in fn_names:
                body = _extract_func_body(py_file, fn_name)
                if body:
                    matched_in_file = True
                    tokens.update(lit_rx.findall(body))
        if matched_in_file:
            scanned_files.append(py_file)

    return tokens, scanned_files


def check_c09_state_enums(ctx: LintContext) -> None:
    """C09: 状态枚举三方一致（registry.yaml == 代码状态机 == 核心文档）。"""
    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    reg_states = [str(s) for s in (ctx.registry.get("states") or [])]
    reg_set = set(reg_states)
    stage_set = {str(s) for st in (ctx.registry.get("stages") or []) for s in (st.get("enters_on") or [])}
    order_set = {str(s) for s in (ctx.registry.get("state_order") or reg_states)}

    for s in sorted(reg_set - stage_set):
        ctx.add("C09", "error", f"状态 {s} 已登记在 states，但未归属任何 stage.enters_on", file=reg_rel)
    for s in sorted(reg_set - order_set):
        ctx.add("C09", "error", f"状态 {s} 已登记在 states，但缺失于 state_order", file=reg_rel)

    scripts_dir = ctx.workspace_root / ".agents" / "skills" / "video-recreation" / "scripts"
    code_set, scanned_files = _collect_state_machine_code_tokens(scripts_dir, ctx.registry)
    if scanned_files:
        for s in sorted(code_set - reg_set):
            ctx.add("C09", "error", f"代码状态机存在未登记状态: {s}", file=_rel_posix(scripts_dir, ctx.workspace_root), suggestion="补入 sop/registry.yaml 的 states/stages/state_order")
        for s in sorted(reg_set - code_set):
            ctx.add("C09", "error", f"registry.yaml 登记的状态在代码状态机中未找到: {s}", file=reg_rel)

    core_docs = [
        ctx.workspace_root / "AGENTS.md",
        ctx.sop_dir / "ROUTING_TABLE.md",
        ctx.workspace_root / ".agents" / "skills" / "video-recreation" / "SKILL.md",
        ctx.workspace_root / ".agents" / "skills" / "video-recreation-p1" / "SKILL.md",
        ctx.workspace_root / ".agents" / "skills" / "video-recreation-p2" / "SKILL.md",
        ctx.workspace_root / ".agents" / "skills" / "video-recreation-p3" / "SKILL.md",
        ctx.workspace_root / ".agents" / "skills" / "video-recreation-p4" / "SKILL.md",
    ]
    doc_seen: set[str] = set()
    existing_docs = [p for p in core_docs if p.is_file()]
    for dp in existing_docs:
        rel_p = _rel_posix(dp, ctx.workspace_root)
        for lineno, line in enumerate(dp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            for tok in STATE_TOKEN_RE.findall(line):
                doc_seen.add(tok)
                if tok not in reg_set:
                    ctx.add("C09", "error", f"文档出现未登记状态枚举: {tok}", file=rel_p, line=lineno, suggestion="核对是否拼写错误或过时状态名")
    if existing_docs:
        for s in sorted(reg_set - doc_seen):
            ctx.add("C09", "warning", f"状态枚举 {s} 未在核心主控/分棒文档中出现", file=reg_rel, suggestion="P3 接入自动状态表区块后将自动同步")


def check_c10_links_and_unregistered(ctx: LintContext) -> None:
    """C10: Markdown 断链与 .agents/skills 未登记 Skill 扫描。"""
    reg_rel = _rel_posix(ctx.sop_dir / "registry.yaml", ctx.workspace_root)
    skills = ctx.registry.get("skills") or []
    ws_skills_dir = ctx.workspace_root / ".agents" / "skills"

    registered_dirs: set[Path] = set()
    for sk in skills:
        sid = str(sk.get("id") or "")
        sk_path = reg.resolve_skill_path(sk, ctx.workspace_root, ctx.global_skills_dir)
        registered_dirs.add(sk_path)
        if not ((sk_path / "SKILL.md").is_file() or (sk_path / "CARD.md").is_file()):
            ctx.add("C10", "error", f"已登记 Skill {sid} 路径缺失或不含 SKILL.md/CARD.md: {sk.get('path')}", file=reg_rel)

    if ws_skills_dir.is_dir():
        for d in sorted(ws_skills_dir.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and d.resolve() not in registered_dirs:
                ctx.add("C10", "error", f".agents/skills 下存在未登记 Skill 目录: {d.name}", file=_rel_posix(d, ctx.workspace_root), suggestion="运行 sop_add_skill.py 或手工登记至 sop/registry.yaml")

    md_files = _collect_glob_files(ctx.workspace_root, ["AGENTS.md", ".agents/skills/**/*.md"], [])
    link_rx = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
    for md in md_files:
        rel_p = _rel_posix(md, ctx.workspace_root)
        cleaned = _strip_md_code(md.read_text(encoding="utf-8", errors="replace"))
        for lineno, line in enumerate(cleaned.splitlines(), 1):
            for raw_target in link_rx.findall(line):
                target = unquote(raw_target.strip().strip("<>"))
                if not target or target.startswith(("#", "http://", "https://", "mailto:", "javascript:", "data:")):
                    continue
                if any(ch in target for ch in ("<", ">", "{", "}", "*")):
                    continue
                target_no_frag = target.split("#", 1)[0].split("?", 1)[0]
                if not target_no_frag:
                    continue
                if target_no_frag.lower().startswith("file:///"):
                    local_s = target_no_frag[8:]
                    if len(local_s) >= 2 and local_s[0] == "/" and local_s[2:3] == ":":
                        local_s = local_s[1:]
                    resolved = Path(local_s)
                else:
                    resolved = (md.parent / target_no_frag).resolve()
                if not resolved.exists():
                    ctx.add("C10", "error", f"Markdown 断链: ({raw_target})", file=rel_p, line=lineno, suggestion="修正目标路径或补齐缺失文件")


def check_c11_auto_blocks(ctx: LintContext) -> None:
    """检查 Markdown 文档中的 <!-- SOP:BEGIN ... -->...<!-- SOP:END --> 是否合法且与 YAML 渲染结果一致。"""
    for md in autofix.iter_autofix_markdown_files(ctx.workspace_root, ctx.sop_dir):
        raw = md.read_text(encoding="utf-8", errors="replace")
        if "SOP:BEGIN" not in raw and "SOP:END" not in raw:
            continue
        rel_p = _rel_posix(md, ctx.workspace_root)
        blocks, parse_errors = autofix.scan_auto_blocks(raw)
        for err in parse_errors:
            ctx.add("C11", "error", err["message"], file=rel_p, line=err.get("line"), suggestion="修正 SOP:BEGIN/SOP:END 配对标记")
        for blk in blocks:
            bname = blk["name"]
            if bname not in autofix.SUPPORTED_BLOCKS:
                ctx.add(
                    "C11",
                    "error",
                    f"未知自动区块名 '{bname}'",
                    file=rel_p,
                    line=blk["start_line"],
                    suggestion=f"请使用支持的区块名: {', '.join(autofix.SUPPORTED_BLOCKS)}",
                )
                continue
            expected = autofix.render_auto_block(bname, md, ctx.workspace_root, ctx.registry, ctx.models, ctx.facts, ctx.channels)
            actual = blk["body"]
            if actual != expected:
                ctx.add(
                    "C11",
                    "error",
                    f"自动区块 '{bname}' 与当前 sop/*.yaml 渲染结果不一致（已漂移）",
                    file=rel_p,
                    line=blk["start_line"],
                    suggestion="运行 python sop_lint.py --fix 同步刷新自动区块",
                )


def check_c12_fallback_sync(ctx: LintContext) -> None:
    """检查 scripts/_sop_fallback.py 记录的 YAML SHA 与正文是否与当前 sop/*.yaml 一致。"""
    for issue in autofix.check_fallback_sync(ctx.sop_dir, ctx.workspace_root):
        ctx.add(
            "C12",
            "error",
            issue["message"],
            file=issue.get("file", ""),
            suggestion=issue.get("suggestion", "运行 python sop_lint.py --fix"),
        )


BASELINE_FILENAME = "lint_baseline.json"

IMAGE_BACKENDS: frozenset[str] = frozenset({"codex", "local", "flow"})
# 主链 Skill 正文（自动区块外）写死“codex 为默认/主力通道”的可疑表述
HARDCODED_CODEX_DEFAULT_RE = re.compile(r"codex_sol_bridge")
HARDCODED_CODEX_DEFAULT_HINT_RE = re.compile(r"\*\*GPT\s*`gpt-6\.2-sol`\*\*|主力通道|全链路主力")
HARDCODED_CODEX_ALLOW_RE = re.compile(r"点名|按需|备选|channels\.yaml|channel_routing")


def check_c13_channels(ctx: LintContext) -> None:
    """校验 sop/channels.yaml 三层分流矩阵引用合法，并提示主链正文残留的写死 codex 默认通道。"""
    data = ctx.channels or {}
    if not data:
        return
    ch_file = _rel_posix(ctx.sop_dir / "channels.yaml", ctx.workspace_root)
    channels = set((data.get("channels") or {}).keys())
    modes = set((data.get("modes") or {}).keys())
    stage_ids = {str(s.get("id")) for s in (ctx.registry.get("stages") or [])}
    states = set(ctx.registry.get("states") or [])
    skills = {str(s.get("id")): s for s in (ctx.registry.get("skills") or [])}

    for mid, m in (data.get("modes") or {}).items():
        msk = (m or {}).get("skill")
        if msk and msk not in skills:
            ctx.add("C13", "error", f"模式 {mid} 引用未登记 Skill: {msk}", file=ch_file, suggestion="先在 registry.yaml 登记该 Skill")

    covered_states: set[str] = set()
    seen_ids: set[str] = set()
    for lane in data.get("lanes") or []:
        lid = str(lane.get("id", "?"))
        if lid in seen_ids:
            ctx.add("C13", "error", f"分流环节 id 重复: {lid}", file=ch_file)
        seen_ids.add(lid)
        st = lane.get("stage")
        if st is not None and str(st) not in stage_ids:
            ctx.add("C13", "error", f"环节 {lid} 的 stage={st} 不在 registry.yaml stages 中", file=ch_file)
        for s in lane.get("states") or []:
            if s not in states:
                ctx.add("C13", "error", f"环节 {lid} 引用未知状态 {s}", file=ch_file, suggestion="与 registry.yaml states 保持一致")
            covered_states.add(s)
        if str(lane.get("skill", "")) not in skills:
            ctx.add("C13", "error", f"环节 {lid} 引用未登记 Skill: {lane.get('skill')}", file=ch_file)
        llm = lane.get("llm") or {}
        review = lane.get("review") or {}
        for key in ("standard", "ext"):
            if key not in llm:
                ctx.add("C13", "error", f"环节 {lid} 缺少 llm.{key} 默认通道", file=ch_file)
        for kind, mapping in (("llm", llm), ("review", review)):
            for mk, cid in mapping.items():
                if mk not in modes:
                    ctx.add("C13", "error", f"环节 {lid} 的 {kind}.{mk} 不是已登记模式 ({', '.join(sorted(modes))})", file=ch_file)
                if cid not in channels:
                    ctx.add("C13", "error", f"环节 {lid} 的 {kind}.{mk}={cid} 不是已登记通道", file=ch_file)
        forbid = set(lane.get("forbid") or [])
        for cid in list(lane.get("alt") or []) + list(forbid):
            if cid not in channels:
                ctx.add("C13", "error", f"环节 {lid} 的 alt/forbid 引用未登记通道 {cid}", file=ch_file)
        for kind, mapping in (("llm", llm), ("review", review)):
            for mk, cid in mapping.items():
                if cid in forbid:
                    ctx.add("C13", "error", f"环节 {lid} 的默认 {kind}.{mk}={cid} 同时被 forbid 禁用", file=ch_file)
        if forbid & set(lane.get("alt") or []):
            ctx.add("C13", "error", f"环节 {lid} 的点名备选与禁用通道冲突: {sorted(forbid & set(lane.get('alt') or []))}", file=ch_file)
        bad_bk = set(lane.get("image_backend") or []) - IMAGE_BACKENDS
        if bad_bk:
            ctx.add("C13", "error", f"环节 {lid} 的 image_backend 非法: {sorted(bad_bk)}（仅 codex/local/flow）", file=ch_file)

    for s in sorted(states - covered_states):
        ctx.add("C13", "warning", f"状态 {s} 未被任何分流环节覆盖", file=ch_file, suggestion="在 channels.yaml lanes 中为该状态指定通道")

    for sid, sk in skills.items():
        if sk.get("scope") != "sop" or sk.get("role") not in ("router", "stage_owner", "runner", "auxiliary"):
            continue
        md = ctx.workspace_root / str(sk.get("path", "")) / "SKILL.md"
        if not md.is_file():
            continue
        text = _strip_auto_blocks(md.read_text(encoding="utf-8", errors="replace"))
        for lineno, line in enumerate(text.splitlines(), 1):
            if (
                HARDCODED_CODEX_DEFAULT_RE.search(line)
                and HARDCODED_CODEX_DEFAULT_HINT_RE.search(line)
                and not HARDCODED_CODEX_ALLOW_RE.search(line)
            ):
                ctx.add(
                    "C13", "warning", "正文疑似写死 codex 为默认通道（与 channels.yaml 双通道分流不一致）",
                    file=_rel_posix(md, ctx.workspace_root), line=lineno,
                    suggestion="改为引用 channels.yaml / channel_routing 自动区块（默认 api，点名切 codex）",
                )


def _finding_fingerprint(item: dict[str, Any], occ: int) -> tuple[str, str, str, int]:
    return (str(item.get("code") or ""), str(item.get("file") or ""), str(item.get("message") or ""), occ)


def load_baseline_entries(sop_dir: Path) -> set[tuple[str, str, str, int]]:
    bp = sop_dir / BASELINE_FILENAME
    if not bp.is_file():
        return set()
    try:
        raw = json.loads(bp.read_text(encoding="utf-8"))
    except Exception:
        return set()
    entries = raw.get("entries") if isinstance(raw, dict) else []
    out: set[tuple[str, str, str, int]] = set()
    for e in entries or []:
        if isinstance(e, dict):
            out.add((str(e.get("code") or ""), str(e.get("file") or ""), str(e.get("message") or ""), int(e.get("occurrence", 1))))
    return out


def save_baseline_file(sop_dir: Path, findings: list[dict[str, Any]], codes: tuple[str, ...] = ("C07",)) -> Path:
    counts: dict[tuple[str, str, str], int] = {}
    entries: list[dict[str, Any]] = []
    for item in findings:
        if item.get("severity") != "warning":
            continue
        if codes and item.get("code") not in codes:
            continue
        key = (str(item.get("code") or ""), str(item.get("file") or ""), str(item.get("message") or ""))
        counts[key] = counts.get(key, 0) + 1
        entries.append({"code": key[0], "file": key[1], "message": key[2], "occurrence": counts[key]})
    payload = {
        "schema": 1,
        "description": "已知历史 warning 基线（仅屏蔽已登记 warning，永不屏蔽 error）。默认 lint 仅显示新增警告，加 --all 显示全部。",
        "entries": entries,
    }
    bp = sop_dir / BASELINE_FILENAME
    bp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return bp


def run_lint(
    workspace_root: str | Path | None = None,
    sop_dir: str | Path | None = None,
    global_skills_dir: str | Path | None = None,
    release_dir: str | Path | None = None,
    as_of_date: str | date | None = None,
    include_baseline: bool = False,
) -> dict[str, Any]:
    s_dir = reg.get_sop_dir(sop_dir)
    ws = reg.get_workspace_root(sop_dir=s_dir, workspace_root=workspace_root)
    g_dir = Path(global_skills_dir).resolve() if global_skills_dir is not None else reg.DEFAULT_GLOBAL_SKILLS_DIR
    data = reg.load_all(sop_dir=s_dir)
    sop_ver = str((data["facts"] or {}).get("sop_version") or (data["registry"] or {}).get("sop_version") or "4.7")
    if release_dir is not None:
        r_dir: Path | None = Path(release_dir).resolve() if str(release_dir) else None
    else:
        default_rel = ws / "release" / reg.get_release_dir_name(sop_ver)
        r_dir = default_rel if default_rel.is_dir() else None
    as_of = as_of_date if isinstance(as_of_date, date) else (date.fromisoformat(as_of_date) if as_of_date else date.today())

    ctx = LintContext(
        workspace_root=ws, sop_dir=s_dir, global_skills_dir=g_dir, release_dir=r_dir, as_of=as_of,
        registry=data["registry"], models=data["models"], facts=data["facts"], deprecated=data["deprecated"],
        channels=reg.load_channels(sop_dir=s_dir),
    )
    # 校验 facts.yaml 与 registry.yaml 版本号同步
    f_ver = str((data["facts"] or {}).get("sop_version") or "").strip()
    r_ver = str((data["registry"] or {}).get("sop_version") or "").strip()
    if f_ver and r_ver and f_ver != r_ver:
        ctx.add(
            "C12",
            "error",
            f"版本号不一致: facts.yaml({f_ver}) != registry.yaml({r_ver})",
            file=_rel_posix(s_dir / "facts.yaml", ws),
            suggestion="统一由 sop/facts.yaml 管理 sop_version 并同步 registry.yaml 后运行 sop_lint.py --fix",
        )
    for fn in (
        check_c01_duplicates, check_c02_triggers, check_c03_produces_overlap,
        check_c04_consumes_chain, check_c05_slots_and_cycles, check_c06_models,
        check_c07_hardcoded_models, check_c08_deprecated, check_c09_state_enums,
        check_c10_links_and_unregistered, check_c11_auto_blocks, check_c12_fallback_sync,
        check_c13_channels,
    ):
        fn(ctx)

    sev_rank = {"error": 0, "warning": 1, "info": 2}
    ctx.findings.sort(key=lambda f: (sev_rank.get(f.severity, 9), f.code, f.file, f.line or 0))
    all_dicts = [f.to_dict() for f in ctx.findings]

    baseline_set = set() if include_baseline else load_baseline_entries(s_dir)
    shown_dicts: list[dict[str, Any]] = []
    suppressed_count = 0
    if baseline_set:
        occ_map: dict[tuple[str, str, str], int] = {}
        for item in all_dicts:
            if item["severity"] == "warning":
                k = (item["code"], item["file"], item["message"])
                occ_map[k] = occ_map.get(k, 0) + 1
                if _finding_fingerprint(item, occ_map[k]) in baseline_set:
                    suppressed_count += 1
                    continue
            shown_dicts.append(item)
    else:
        shown_dicts = all_dicts

    by_check = {code: {"name": name, "total": 0, "errors": 0, "warnings": 0, "info": 0} for code, name in CHECK_META}
    for item in shown_dicts:
        b = by_check[item["code"]]
        b["total"] += 1
        key = "errors" if item["severity"] == "error" else ("warnings" if item["severity"] == "warning" else "info")
        b[key] += 1

    return {
        "meta": {
            "workspace_root": str(ws),
            "sop_dir": str(s_dir),
            "release_dir": str(r_dir) if r_dir else "",
            "as_of": as_of.isoformat(),
            "sop_version": sop_ver,
            "include_baseline": include_baseline,
        },
        "summary": {
            "total": len(shown_dicts),
            "errors": sum(1 for item in shown_dicts if item["severity"] == "error"),
            "warnings": sum(1 for item in shown_dicts if item["severity"] == "warning"),
            "suppressed_baseline": suppressed_count,
            "by_check": by_check,
        },
        "findings": shown_dicts,
    }


def format_markdown_report(report: dict[str, Any], max_details: int = 20) -> str:
    s = report["summary"]
    sup = int(s.get("suppressed_baseline") or 0)
    sup_note = f"；已按 `{BASELINE_FILENAME}` 隐藏历史基线警告 **{sup}** 条，加 `--all` 查看全量" if sup else ""
    lines = [
        f"# SOP Lint 基线报告（as_of={report['meta']['as_of']} · v{report['meta'].get('sop_version')}）",
        "",
        f"- 总计：**{s['total']}** 条（error: **{s['errors']}**，warning: **{s['warnings']}**{sup_note}）",
        "",
        "## 按检查项分类计数",
        "",
        "| 编号 | 检查项 | 总数 | Error | Warning |",
        "|---|---|---:|---:|---:|",
    ]
    for code, name in CHECK_META:
        b = s["by_check"][code]
        lines.append(f"| {code} | {name} | {b['total']} | {b['errors']} | {b['warnings']} |")
    lines.extend(["", f"## 前 {max_details} 条明细", ""])
    shown = report["findings"][:max_details]
    if not shown:
        lines.append("（无命中项，全绿）")
    for idx, item in enumerate(shown, 1):
        loc = f"{item['file']}:{item['line']}" if item.get("line") else (item.get("file") or "-")
        sug = f" → {item['suggestion']}" if item.get("suggestion") else ""
        lines.append(f"{idx}. `[{item['code']}][{item['severity'].upper()}]` `{loc}` {item['message']}{sug}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="复刻 SOP 冲突与一致性检查器（含 --fix 与基线过滤）")
    ap.add_argument("--fix", action="store_true", help="刷新自动生成的 _sop_fallback.py 与 Markdown 自动区块")
    ap.add_argument("--all", dest="show_all", action="store_true", help="显示全部警告（包含 lint_baseline.json 中已登记的历史警告）")
    ap.add_argument("--update-baseline", action="store_true", help="将当前全部 C07 警告写入 sop/lint_baseline.json")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出完整报告")
    ap.add_argument("--markdown", type=str, default="", help="将 Markdown 报告写入指定路径")
    ap.add_argument("--max-details", type=int, default=20, help="报告展示的最大明细条数")
    ap.add_argument("--as-of", type=str, default=None, help="基准日期 YYYY-MM-DD（默认今日）")
    ap.add_argument("--workspace", type=str, default=None, help="覆盖工作区根目录")
    ap.add_argument("--sop-dir", type=str, default=None, help="覆盖 sop/ 目录")
    ap.add_argument("--global-skills-dir", type=str, default=None, help="覆盖全局 skills 目录")
    ap.add_argument("--release-dir", type=str, default=None, help="覆盖 release 镜像目录")
    ap.add_argument("--strict", action="store_true", help="warning 也返回非零退出码")
    args = ap.parse_args(argv)

    if args.fix:
        fix_res = autofix.apply_autofix(workspace_root=args.workspace, sop_dir=args.sop_dir)
        reg.clear_cache()
        if fix_res["updated_files"]:
            print(f"[sop_lint --fix] 已刷新 {len(fix_res['updated_files'])} 个文件: " + ", ".join(fix_res["updated_files"]), file=sys.stderr)
        else:
            print("[sop_lint --fix] 所有自动文件与区块均已最新，无需改动", file=sys.stderr)

    if args.update_baseline:
        full_rep = run_lint(
            workspace_root=args.workspace, sop_dir=args.sop_dir,
            global_skills_dir=args.global_skills_dir, release_dir=args.release_dir,
            as_of_date=args.as_of, include_baseline=True,
        )
        bp = save_baseline_file(reg.get_sop_dir(args.sop_dir), full_rep["findings"], codes=("C07",))
        c07_cnt = sum(1 for f in full_rep["findings"] if f["code"] == "C07" and f["severity"] == "warning")
        print(f"[sop_lint --update-baseline] 已写入 {c07_cnt} 条 C07 基线警告到 {bp}", file=sys.stderr)

    report = run_lint(
        workspace_root=args.workspace, sop_dir=args.sop_dir,
        global_skills_dir=args.global_skills_dir, release_dir=args.release_dir,
        as_of_date=args.as_of, include_baseline=args.show_all,
    )
    if args.markdown:
        out_p = Path(args.markdown)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(format_markdown_report(report, max_details=args.max_details), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_markdown_report(report, max_details=args.max_details))
    if report["summary"]["errors"] > 0 or (args.strict and report["summary"]["warnings"] > 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
