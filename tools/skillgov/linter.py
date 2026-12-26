"""Skill-as-Code 全域编译器式静态检查（C14–C22），并与既有 sop_lint.py（C01–C13）衔接。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .compiler import _skill_fingerprint, load_compiled_headers
from .graph import SkillGraph
from .loader import (
    GLOBAL_CONFIG_ROOT,
    GOV_DIR,
    WORKSPACE_ROOT,
    discover_disk_skills,
    discover_index_yamls,
    extract_index_triggers,
    load_adrs,
    load_contracts,
    load_policies,
    load_registry,
    load_yaml_file,
    norm_rel_posix,
    resolve_policy_key,
    resolve_ref_path,
)


@dataclass
class LintFinding:
    code: str
    severity: str  # ERROR | WARNING
    location: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "location": self.location,
            "message": self.message,
        }


def _check_c14_index_yamls(
    findings: list[LintFinding],
    workspace: Path,
    global_root: Path,
) -> None:
    """C14: 全量解析所有 index.yaml（零静默跳过）并校验 cards/linked/always_allow 存在。"""
    for idx_path in discover_index_yamls(workspace / ".agents" / "skills", global_root / "skills"):
        loc = str(idx_path).replace("\\", "/")
        try:
            data = load_yaml_file(idx_path)
        except Exception as exc:
            findings.append(LintFinding("C14", "ERROR", loc, f"index.yaml YAML 语法解析失败（会导致 sop_route 静默丢失保护）: {exc}"))
            continue
        if not isinstance(data, dict) or not data.get("pipeline"):
            findings.append(LintFinding("C14", "ERROR", loc, "index.yaml 缺少 pipeline 字段或顶层非映射"))
            continue
        root_dir = idx_path.parent.parent
        if data.get("root"):
            root_dir = (idx_path.parent / str(data["root"])).resolve()
        for rel in data.get("always_allow") or []:
            if not (root_dir / str(rel)).exists():
                findings.append(LintFinding("C14", "ERROR", loc, f"always_allow 引用路径不存在: {rel}"))
        for task in data.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            tid = task.get("id", "?")
            for card in task.get("cards") or []:
                if not (root_dir / str(card)).exists():
                    findings.append(LintFinding("C14", "ERROR", f"{loc}#{tid}", f"task card 文件不存在: {card}"))
            for lnk in task.get("linked") or []:
                p = lnk.get("path") if isinstance(lnk, dict) else lnk
                if p and not (root_dir / str(p)).exists():
                    findings.append(LintFinding("C14", "ERROR", f"{loc}#{tid}", f"task linked 文件不存在: {p}"))


def _check_c15_adr_integrity(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
    global_root: Path,
) -> None:
    """C15: 校验所有 ADR 结构完整、所锁 policy_keys/files 存在、无互斥双锁冲突。"""
    policies = load_policies(gov_dir)
    adrs = load_adrs(gov_dir)
    required = ("id", "title", "status", "rule_summary", "why", "invariants", "locks", "do_not_change_unless")
    seen_ids: set[str] = set()
    key_owners: dict[str, list[str]] = {}

    for adr in adrs:
        loc = adr.get("_file", "governance/decisions")
        aid = adr.get("id")
        if not aid:
            findings.append(LintFinding("C15", "ERROR", loc, "ADR 缺少 id 字段"))
            continue
        if aid in seen_ids:
            findings.append(LintFinding("C15", "ERROR", loc, f"重复的 ADR ID: {aid}"))
        seen_ids.add(aid)
        for field in required:
            if not adr.get(field):
                findings.append(LintFinding("C15", "ERROR", loc, f"{aid} 缺少必填字段: {field}"))
        locks = adr.get("locks") or {}
        for k in locks.get("policy_keys") or []:
            ok, _ = resolve_policy_key(policies, str(k))
            if not ok:
                findings.append(LintFinding("C15", "ERROR", loc, f"{aid} 锁定的 policy_key 在 policies.yaml 中不存在: {k}"))
            if adr.get("status") == "accepted":
                key_owners.setdefault(str(k), []).append(aid)
        for f in locks.get("files") or []:
            rp = resolve_ref_path(str(f), workspace, global_root)
            if not rp.exists():
                findings.append(LintFinding("C15", "ERROR", loc, f"{aid} 锁定的文件不存在: {f}"))

    for k, owners in key_owners.items():
        if len(owners) > 1:
            findings.append(LintFinding("C15", "ERROR", "governance/decisions", f"多个 accepted ADR 同时锁定同一 policy_key ({k}): {owners}"))


def _check_c16_policy_single_source(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
) -> None:
    """C16: 检查关键规则文件与通道配置是否存在已被 L1 策略禁止的新增硬编码。"""
    policies = load_policies(gov_dir)
    retired = (policies.get("llm_economics") or {}).get("gpt_dual_channel", {}).get("retired_channels") or []
    ch_path = workspace / ".agents" / "skills" / "video-recreation" / "sop" / "channels.yaml"
    if ch_path.is_file():
        ch = load_yaml_file(ch_path) or {}
        for lane in ch.get("lanes") or []:
            if not isinstance(lane, dict):
                continue
            lid = lane.get("id", "?")
            for block_name in ("llm", "review"):
                blk = lane.get(block_name)
                if isinstance(blk, dict):
                    for mode, val in blk.items():
                        if val in retired:
                            findings.append(LintFinding(
                                "C16", "ERROR", f"channels.yaml#{lid}",
                                f"lane {lid}.{block_name}.{mode} 仍在路由至已弃用通道: {val}",
                            ))
            for alt in lane.get("alt") or []:
                if alt in retired:
                    findings.append(LintFinding(
                        "C16", "ERROR", f"channels.yaml#{lid}",
                        f"lane {lid}.alt 仍包含已弃用通道: {alt}",
                    ))


def _check_c17_cache_cost_invariant(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
) -> None:
    """C17: 校验星形缓存与思考档位经济不变式（ADR-0007 supersedes ADR-0001，严禁降 low 破坏星形缓存）。"""
    policies = load_policies(gov_dir)
    gv = (policies.get("llm_economics") or {}).get("gemini_official_video") or {}
    lvl = str(gv.get("thinking_level_l1_l2_l3", "")).lower()
    allowed_raw = gv.get("allowed_thinking_levels_l1_l2_l3") or ["high", "medium"]
    allowed = {str(x).lower() for x in allowed_raw} & {"high", "medium"}
    forbidden = [str(x).lower() for x in (gv.get("forbidden_thinking_levels_l1_l2_l3") or [])]
    if not gv.get("star_cache_enabled"):
        findings.append(LintFinding("C17", "ERROR", "governance/policies.yaml", "star_cache_enabled 被关闭，违反 ADR-0007 星形缓存不变式"))
    if "low" not in forbidden:
        findings.append(LintFinding(
            "C17", "ERROR", "governance/policies.yaml",
            "gemini_official_video.forbidden_thinking_levels_l1_l2_l3 必须包含 'low'（违反 ADR-0007 禁 low 锁）",
        ))
    if lvl in forbidden or lvl not in allowed:
        findings.append(LintFinding(
            "C17", "ERROR", "governance/policies.yaml",
            f"gemini_official_video.thinking_level_l1_l2_l3={lvl!r} 违反 ADR-0007（禁止 low，须为 high 或同链一致 medium 保星形缓存）",
        ))
    # 抽检 video_eye.py 核心常量未把 L1/L2/L3 默认档位改成 low
    ve = workspace / "tools" / "ext_collab" / "video_eye.py"
    if ve.is_file():
        txt = ve.read_text(encoding="utf-8", errors="replace")
        bad_default = re.search(r"DEFAULT_THINKING_LEVEL\s*=\s*['\"]low['\"]", txt)
        bad_stage_low = re.search(r"['\"](?:L1|L2|L3|PATCH)['\"]\s*:\s*['\"]low['\"]", txt)
        if bad_default or bad_stage_low:
            findings.append(LintFinding("C17", "ERROR", "tools/ext_collab/video_eye.py", "检测到 L1/L2/L3/PATCH 默认思考档位为 'low'，违反 ADR-0007 星形缓存锁"))


def _check_c18_constitution_budget(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
    global_root: Path,
) -> None:
    """C18: 检查 L0 宪法文件（GEMINI.md / AGENTS.md）行数与字节预算，防常驻上下文膨胀。"""
    budgets = (load_policies(gov_dir).get("constitution_budgets") or {})
    checks = [
        (global_root / "GEMINI.md", budgets.get("global_gemini_md_max_lines", 60), budgets.get("global_gemini_md_max_bytes", 8500)),
        (workspace / "AGENTS.md", budgets.get("workspace_agents_md_max_lines", 60), budgets.get("workspace_agents_md_max_bytes", 8500)),
    ]
    for path, max_lines, max_bytes in checks:
        if not path.is_file():
            findings.append(LintFinding("C18", "ERROR", str(path), "L0 宪法文件缺失"))
            continue
        raw = path.read_bytes()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        loc = str(path).replace("\\", "/")
        if len(lines) > int(max_lines):
            findings.append(LintFinding("C18", "ERROR", loc, f"L0 宪法超出行数上限: {len(lines)} > {max_lines}（增一须删一）"))
        if len(raw) > int(max_bytes):
            findings.append(LintFinding("C18", "WARNING", loc, f"L0 宪法超出字节上限: {len(raw)}B > {max_bytes}B"))


def _check_c19_cross_domain_triggers(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
    global_root: Path,
) -> None:
    """C19: 全域 36 个活跃 Skill（含 SKILL.md + index.yaml）触发词防撞检查。"""
    reg = load_registry(gov_dir)
    exempt_pairs: set[tuple[str, str, str]] = set()
    for ex in reg.get("trigger_exemptions") or []:
        sks = ex.get("skills") or []
        trigs = ex.get("triggers") or []
        for i in range(len(sks)):
            for j in range(i + 1, len(sks)):
                a, b = sorted([str(sks[i]), str(sks[j])])
                for t in trigs:
                    exempt_pairs.add((a, b, str(t).strip().lower()))

    tmap: dict[str, set[str]] = {}
    for d in discover_disk_skills(workspace / ".agents" / "skills", global_root / "skills"):
        for t in d["triggers"]:
            tmap.setdefault(t.strip().lower(), set()).add(d["id"])
    # index.yaml 路由表会把同 pipeline 的 members/runners 触发词聚合进来；
    # 同一 pipeline 的总控与其 members/runners 之间属于合法路由聚合，不视为撞车。
    router_members: dict[str, set[str]] = {}
    for idx_path in discover_index_yamls(workspace / ".agents" / "skills", global_root / "skills"):
        try:
            data = load_yaml_file(idx_path)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        owner = idx_path.parent.name
        mset = set(str(x) for x in (data.get("members") or []))
        for task in data.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            for r in task.get("runners") or []:
                mset.add(str(r))
            for card in task.get("cards") or []:
                mset.add(str(card).replace("\\", "/").split("/")[0])
            for t in task.get("triggers") or []:
                if isinstance(t, str) and t.strip():
                    tmap.setdefault(t.strip().lower(), set()).add(owner)
        router_members[owner] = mset

    for trig, owners_set in sorted(tmap.items()):
        owners = sorted(owners_set)
        if len(owners) <= 1:
            continue
        for i in range(len(owners)):
            for j in range(i + 1, len(owners)):
                a, b = owners[i], owners[j]
                if b in router_members.get(a, set()) or a in router_members.get(b, set()):
                    continue
                pair = (a, b, trig)
                if pair not in exempt_pairs:
                    findings.append(LintFinding(
                        "C19", "ERROR", "governance/registry.yaml",
                        f"跨域触发词撞车 [{trig}] -> {a} vs {b}（请消歧或在 trigger_exemptions 显式声明优先级）",
                    ))


def _check_c20_registry_and_headers_sync(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
    global_root: Path,
) -> None:
    """C20: 校验磁盘活跃 Skill 与 registry.yaml 一一对应，且编译头文件 skill_headers.json 未过期。"""
    reg = load_registry(gov_dir)
    reg_ids = {s["id"]: s for s in (reg.get("skills") or []) if isinstance(s, dict) and s.get("id")}
    disk_skills = discover_disk_skills(workspace / ".agents" / "skills", global_root / "skills")
    disk_map = {d["id"]: d for d in disk_skills}

    for sid in sorted(set(disk_map) - set(reg_ids)):
        findings.append(LintFinding("C20", "ERROR", str(disk_map[sid]["dir"]), f"磁盘存在未登记的活跃 Skill: {sid}（请先登记进 governance/registry.yaml）"))
    for sid in sorted(set(reg_ids) - set(disk_map)):
        if reg_ids[sid].get("status") != "archived":
            findings.append(LintFinding("C20", "ERROR", "governance/registry.yaml", f"幽灵登记 Skill 在磁盘不存在: {sid}"))

    headers_fp = gov_dir / ".compiled" / "skill_headers.json"
    if not headers_fp.is_file():
        findings.append(LintFinding("C20", "ERROR", "governance/.compiled/skill_headers.json", "缺少编译头文件，请运行 `python -B tools/skillctl.py compile`"))
        return
    compiled = load_compiled_headers(workspace, gov_dir, global_root)
    headers = compiled.get("headers") or {}
    for sid, d in disk_map.items():
        if sid not in headers:
            findings.append(LintFinding("C20", "ERROR", "governance/.compiled/skill_headers.json", f"头文件缺失 {sid}，请运行 skillctl compile"))
            continue
        cur_sha = _skill_fingerprint(d["dir"])
        if headers[sid].get("sha16") != cur_sha:
            findings.append(LintFinding("C20", "ERROR", "governance/.compiled/skill_headers.json", f"Skill {sid} 内容已变更但头文件未重编（请运行 skillctl compile）"))


def _artifact_covered(artifact: str, pool: list[str]) -> bool:
    """严格路径/文件名段匹配，避免 cuts.csv 误匹配 renamed_cuts.csv。"""
    a = artifact.strip().replace("\\", "/").lower()
    for item in pool:
        it = str(item).strip().replace("\\", "/").lower()
        if a == it or it.endswith("/" + a) or a.endswith("/" + it):
            return True
    return False


def _check_c21_edge_contract_alignment(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
    global_root: Path,
) -> None:
    """C21: 强弱边与 SOP 推进交接契约对齐检查（核心防上下对不上）。"""
    sg = SkillGraph(workspace=workspace, gov_dir=gov_dir, global_root=global_root)
    contracts = load_contracts(gov_dir)

    for e in sg.edges:
        if e["type"] != "flow_next":
            continue
        src, dst = e["src"], e["dst"]
        if src not in sg.skills or dst not in sg.skills:
            continue
        src_pub = sg.skills[src].get("public_interface") or {}
        dst_pub = sg.skills[dst].get("public_interface") or {}
        # 上游交接物可来自本阶段直接产出（outputs）或跨阶段透传产物（inputs）
        src_avail = [str(x) for x in (src_pub.get("outputs") or [])] + [str(x) for x in (src_pub.get("inputs") or [])]
        dst_ins = [str(x) for x in (dst_pub.get("inputs") or [])]

        # 1. 上游产出/透传与下游输入必须严格覆盖交接产物
        for art in e.get("artifacts") or []:
            if not _artifact_covered(str(art), src_avail):
                findings.append(LintFinding(
                    "C21", "ERROR", f"registry.yaml#{src}->{dst}",
                    f"SOP 交接断口：flow_next 声明产物 '{art}' 不在上游 {src}.public_interface.outputs/inputs 中",
                ))
            if not _artifact_covered(str(art), dst_ins):
                findings.append(LintFinding(
                    "C21", "ERROR", f"registry.yaml#{src}->{dst}",
                    f"SOP 交接断口：flow_next 声明产物 '{art}' 不在下游 {dst}.public_interface.inputs 中",
                ))

        # 2. 若双方声明了 state_out / state_in，校验状态机交接有交集
        s_out = set(src_pub.get("state_out") or [])
        d_in = set(dst_pub.get("state_in") or [])
        if s_out and d_in and not (s_out & d_in):
            findings.append(LintFinding(
                "C21", "ERROR", f"registry.yaml#{src}->{dst}",
                f"状态机交接错位：{src}.state_out={sorted(s_out)} 与 {dst}.state_in={sorted(d_in)} 无交集",
            ))

        # 3. 校验 handoff_contract 文件与契约段落存在
        hc = str(e.get("handoff_contract") or "").strip()
        if hc:
            c_file, _, c_sec = hc.partition("#")
            c_norm = c_file.replace("\\", "/")
            if c_norm not in contracts:
                findings.append(LintFinding("C21", "ERROR", f"registry.yaml#{src}->{dst}", f"引用的契约文件不存在: {c_norm}"))
            elif c_sec:
                handoffs = contracts[c_norm].get("handoffs") or {}
                if c_sec not in handoffs:
                    findings.append(LintFinding("C21", "ERROR", f"{c_norm}#{c_sec}", f"契约文件 {c_norm} 中缺少交接段 '{c_sec}'"))


def _check_c22_dangling_refs_and_anchors(
    findings: list[LintFinding],
    workspace: Path,
    gov_dir: Path,
    global_root: Path,
) -> None:
    """C22: 校验全部四类边目标节点、uses_scripts、rules 文件及声明语义锚点均无悬空引用。"""
    sg = SkillGraph(workspace=workspace, gov_dir=gov_dir, global_root=global_root)
    compiled = load_compiled_headers(workspace, gov_dir, global_root) if (gov_dir / ".compiled" / "skill_headers.json").is_file() else {}
    headers = compiled.get("headers") or {}

    for rid, rule in sg.rules.items():
        rp = resolve_ref_path(rule.get("path", ""), workspace, global_root)
        if not rp.exists():
            findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{rid}", f"规则文件不存在: {rule.get('path')}"))
        for sid in rule.get("applies_to") or []:
            if sid not in sg.skills:
                findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{rid}", f"applies_to 引用了不存在的 Skill: {sid}"))

    for sid, sk in sg.skills.items():
        # L4 只读参考库禁反向依赖 L0-L3
        if sk.get("layer") == "L4" or sk.get("readonly_append_only"):
            rels = sk.get("relations") or {}
            if rels.get("hard_dep") or rels.get("soft_ref") or rels.get("flow_next"):
                findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{sid}", "L4 只读参考库禁止反向依赖其它 Skill"))
        for sp in sk.get("uses_scripts") or []:
            if not resolve_ref_path(sp, workspace, global_root).exists():
                findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{sid}", f"uses_scripts 路径不存在: {sp}"))

    for e in sg.edges:
        et = e["type"]
        dst = e["dst"]
        if et in ("hard_dep", "soft_ref", "flow_next"):
            if dst not in sg.skills:
                findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{e['src']}", f"{et} 悬空引用不存在的 Skill: {dst}"))
            for anc in e.get("anchors") or []:
                avail = (headers.get(dst) or {}).get("anchors") or []
                if anc not in avail:
                    findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{e['src']}->{dst}", f"hard_dep 引用的语义锚点 '{anc}' 在目标 Skill 中不存在"))
        elif et == "policy_lock":
            if dst not in sg.adr_map:
                findings.append(LintFinding("C22", "ERROR", f"registry.yaml#{e['src']}", f"policy_lock 悬空引用不存在的 ADR: {dst}"))


def run_governance_lint(
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
    include_sop_lint: bool = True,
) -> dict[str, Any]:
    """执行 C14–C22 全域静态检查，并可选串接既有 video-recreation sop_lint.py（C01–C13）。"""
    findings: list[LintFinding] = []
    _check_c14_index_yamls(findings, workspace, global_root)
    _check_c15_adr_integrity(findings, workspace, gov_dir, global_root)
    _check_c16_policy_single_source(findings, workspace, gov_dir)
    _check_c17_cache_cost_invariant(findings, workspace, gov_dir)
    _check_c18_constitution_budget(findings, workspace, gov_dir, global_root)
    _check_c19_cross_domain_triggers(findings, workspace, gov_dir, global_root)
    _check_c20_registry_and_headers_sync(findings, workspace, gov_dir, global_root)
    _check_c21_edge_contract_alignment(findings, workspace, gov_dir, global_root)
    _check_c22_dangling_refs_and_anchors(findings, workspace, gov_dir, global_root)

    sop_rc = 0
    sop_summary = ""
    if include_sop_lint:
        sop_script = workspace / ".agents" / "skills" / "video-recreation" / "scripts" / "sop_lint.py"
        if sop_script.is_file():
            env = dict(os.environ)
            env["AGY_WORKSPACE_ROOT"] = str(workspace.resolve())
            env["AGY_GLOBAL_CONFIG_ROOT"] = str(global_root.resolve())
            cmd = [
                sys.executable, "-B", str(sop_script),
                "--workspace", str(workspace.resolve()),
                "--global-skills-dir", str((global_root / "skills").resolve()),
            ]
            proc = subprocess.run(
                cmd,
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            sop_rc = proc.returncode
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            sop_summary = lines[1] if len(lines) > 1 else (lines[0] if lines else "")
            if sop_rc != 0:
                findings.append(LintFinding("C01-C13", "ERROR", "video-recreation/scripts/sop_lint.py", f"sop_lint 返回非零退出码 ({sop_rc}): {sop_summary}"))

    errors = [f for f in findings if f.severity == "ERROR"]
    warnings = [f for f in findings if f.severity == "WARNING"]
    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "sop_lint_rc": sop_rc,
        "sop_lint_summary": sop_summary,
        "findings": [f.to_dict() for f in findings],
    }
