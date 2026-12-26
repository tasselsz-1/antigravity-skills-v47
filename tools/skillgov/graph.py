"""四类强类型关系图（hard_dep / soft_ref / flow_next / policy_lock）、分级影响分析与删除引用检查。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .loader import (
    GLOBAL_CONFIG_ROOT,
    GOV_DIR,
    STATE_DIR,
    WORKSPACE_ROOT,
    load_adrs,
    load_contracts,
    load_policies,
    load_registry,
    norm_rel_posix,
    resolve_policy_key,
    resolve_ref_path,
)

EDGE_TYPES = ("hard_dep", "soft_ref", "flow_next", "policy_lock")


class SkillGraph:
    """全域 Skill / Rule / ADR / Policy / Contract 强类型有向图。"""

    def __init__(
        self,
        workspace: Path = WORKSPACE_ROOT,
        gov_dir: Path = GOV_DIR,
        global_root: Path = GLOBAL_CONFIG_ROOT,
    ) -> None:
        self.workspace = workspace.resolve()
        self.gov_dir = gov_dir.resolve()
        self.global_root = global_root.resolve()
        self.policies = load_policies(self.gov_dir)
        self.registry = load_registry(self.gov_dir)
        self.adrs = load_adrs(self.gov_dir)
        self.contracts = load_contracts(self.gov_dir)

        self.skills: dict[str, dict[str, Any]] = {}
        self.rules: dict[str, dict[str, Any]] = {}
        self.adr_map: dict[str, dict[str, Any]] = {}
        self.edges: list[dict[str, Any]] = []
        self._build()

    def _build(self) -> None:
        for adr in self.adrs:
            aid = adr.get("id")
            if aid:
                self.adr_map[aid] = adr
        for rule in self.registry.get("rules") or []:
            rid = rule.get("id")
            if not rid:
                continue
            self.rules[rid] = rule
            for aid in rule.get("policy_locks") or []:
                self.edges.append({"src": rid, "dst": aid, "type": "policy_lock", "reason": "rule受ADR约束"})
            for sid in rule.get("applies_to") or []:
                self.edges.append({"src": rid, "dst": sid, "type": "rule_applies", "reason": "条件规则适用范围"})
        for sk in self.registry.get("skills") or []:
            sid = sk.get("id")
            if not sid:
                continue
            self.skills[sid] = sk
            rels = sk.get("relations") or {}
            for item in rels.get("hard_dep") or []:
                tgt = item["target"] if isinstance(item, dict) else str(item)
                self.edges.append({
                    "src": sid,
                    "dst": tgt,
                    "type": "hard_dep",
                    "reason": item.get("reason", "") if isinstance(item, dict) else "",
                    "anchors": item.get("anchors", []) if isinstance(item, dict) else [],
                })
            for item in rels.get("soft_ref") or []:
                tgt = item["target"] if isinstance(item, dict) else str(item)
                self.edges.append({
                    "src": sid,
                    "dst": tgt,
                    "type": "soft_ref",
                    "reason": item.get("reason", "") if isinstance(item, dict) else "",
                })
            for item in rels.get("flow_next") or []:
                tgt = item["target"] if isinstance(item, dict) else str(item)
                self.edges.append({
                    "src": sid,
                    "dst": tgt,
                    "type": "flow_next",
                    "handoff_contract": item.get("handoff_contract", "") if isinstance(item, dict) else "",
                    "artifacts": item.get("artifacts", []) if isinstance(item, dict) else [],
                })
            for aid in rels.get("policy_lock") or []:
                self.edges.append({"src": sid, "dst": str(aid), "type": "policy_lock", "reason": "受L1决策锁保护"})

    def outgoing(self, node_id: str, edge_type: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.edges if e["src"] == node_id and (edge_type is None or e["type"] == edge_type)]

    def incoming(self, node_id: str, edge_type: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.edges if e["dst"] == node_id and (edge_type is None or e["type"] == edge_type)]

    def adrs_locking_file(self, file_path: str | Path) -> list[dict[str, Any]]:
        """返回锁定指定文件路径的全部 accepted ADR。"""
        norm_target = self._normalize_any_path(file_path)
        hits: list[dict[str, Any]] = []
        for adr in self.adrs:
            if adr.get("status") != "accepted":
                continue
            files = (adr.get("locks") or {}).get("files") or []
            for f in files:
                if self._normalize_any_path(f) == norm_target:
                    hits.append(adr)
                    break
        return hits

    def adrs_locking_policy_key(self, key: str) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for adr in self.adrs:
            if adr.get("status") != "accepted":
                continue
            keys = (adr.get("locks") or {}).get("policy_keys") or []
            if any(key == k or key.startswith(k + ".") or k.startswith(key + ".") for k in keys):
                hits.append(adr)
        return hits

    def _normalize_any_path(self, raw: str | Path) -> str:
        s = str(raw).strip().replace("\\", "/")
        if s.startswith("global:"):
            return str(resolve_ref_path(s, self.workspace, self.global_root)).replace("\\", "/").lower()
        p = Path(s)
        if not p.is_absolute():
            p = (self.workspace / p).resolve()
        else:
            p = p.resolve()
        return str(p).replace("\\", "/").lower()

    def _match_target(self, target: str) -> tuple[str, str]:
        """识别输入 target 类型：skill | rule | adr | policy_key | file。"""
        t = target.strip()
        if t in self.skills:
            return "skill", t
        if t in self.rules:
            return "rule", t
        if t in self.adr_map:
            return "adr", t
        # 优先精确匹配 policies.yaml 中的策略键
        if resolve_policy_key(self.policies, t)[0]:
            return "policy_key", t
        # 尝试匹配 rule 文件路径或 skill 目录内路径
        norm_t = self._normalize_any_path(t)
        for rid, r in self.rules.items():
            if self._normalize_any_path(r.get("path", "")) == norm_t:
                return "rule", rid
        for sid, sk in self.skills.items():
            sk_dir = self._normalize_any_path(sk.get("path", ""))
            if norm_t == sk_dir or norm_t.startswith(sk_dir + "/"):
                return "skill", sid
        return "file", t

    def impact(self, target: str, change_type: str = "auto", *, record_receipt: bool = False) -> dict[str, Any]:
        """分级影响分析：区分必同步 hard_dep、接口联动 soft_ref、交接对齐 flow_next 与命中 ADR 锁。"""
        kind, ident = self._match_target(target)
        must_sync_hard: list[dict[str, Any]] = []
        interface_soft: list[dict[str, Any]] = []
        handoff_flow: list[dict[str, Any]] = []
        hit_adrs: dict[str, dict[str, Any]] = {}
        related_rules: list[str] = []
        related_contracts: set[str] = set()
        related_scripts: set[str] = set()

        def _add_adr(adr: dict[str, Any]) -> None:
            aid = adr.get("id")
            if aid:
                hit_adrs[aid] = adr

        # 1. 文件级 / 策略键级 ADR 锁检测
        for adr in self.adrs_locking_file(target):
            _add_adr(adr)
        if kind == "policy_key":
            for adr in self.adrs_locking_policy_key(ident):
                _add_adr(adr)
        elif kind == "adr" and ident in self.adr_map:
            _add_adr(self.adr_map[ident])

        # 2. 按目标类型收集受波及节点
        seed_skills: set[str] = set()
        if kind == "skill":
            seed_skills.add(ident)
            sk = self.skills[ident]
            for aid in (sk.get("relations") or {}).get("policy_lock") or []:
                if aid in self.adr_map and self.adr_map[aid].get("status") == "accepted":
                    _add_adr(self.adr_map[aid])
            for e in self.incoming(ident, "rule_applies"):
                related_rules.append(e["src"])
            for sp in sk.get("uses_scripts") or []:
                related_scripts.add(sp)
            # 文件本身可能就是被锁 Skill
            for adr in self.adrs_locking_file(sk.get("path", "")):
                _add_adr(adr)
            sk_entry = resolve_ref_path(sk.get("path", ""), self.workspace, self.global_root) / "SKILL.md"
            for adr in self.adrs_locking_file(sk_entry):
                _add_adr(adr)
        elif kind == "rule":
            related_rules.append(ident)
            r = self.rules[ident]
            for aid in r.get("policy_locks") or []:
                if aid in self.adr_map:
                    _add_adr(self.adr_map[aid])
            for sid in r.get("applies_to") or []:
                seed_skills.add(sid)
        elif kind in ("adr", "policy_key", "file"):
            for aid in list(hit_adrs.keys()):
                for e in self.incoming(aid, "policy_lock"):
                    if e["src"] in self.skills:
                        seed_skills.add(e["src"])
                    elif e["src"] in self.rules:
                        related_rules.append(e["src"])
            # 若是脚本文件，反查 uses_scripts
            norm_t = self._normalize_any_path(target)
            for sid, sk in self.skills.items():
                for sp in sk.get("uses_scripts") or []:
                    if self._normalize_any_path(sp) == norm_t:
                        seed_skills.add(sid)
                        related_scripts.add(sp)

        effective_mode = change_type
        if effective_mode == "auto":
            if hit_adrs or kind in ("adr", "policy_key"):
                effective_mode = "policy"
            elif target.replace("\\", "/").startswith("governance/contracts/"):
                effective_mode = "contract"
            else:
                effective_mode = "auto"

        # 3. 按四类边分级传导
        for sid in sorted(seed_skills):
            # hard_dep：双向强耦合（改 A 影响依赖 A 的人，且 A 也依赖目标）
            for e in self.incoming(sid, "hard_dep"):
                must_sync_hard.append({"skill": e["src"], "direction": "downstream_depends_on_target", "reason": e.get("reason", "")})
            for e in self.outgoing(sid, "hard_dep"):
                must_sync_hard.append({"skill": e["dst"], "direction": "target_depends_on", "reason": e.get("reason", "")})

            # soft_ref：仅改公开接口时影响调用方（internal 模式自动截断）
            for e in self.incoming(sid, "soft_ref"):
                interface_soft.append({
                    "skill": e["src"],
                    "direction": "caller_uses_target_interface",
                    "triggered": effective_mode in ("contract", "policy", "auto"),
                    "reason": e.get("reason", ""),
                })

            # flow_next：仅改交接产物/字段/状态时影响上下游（internal 模式自动截断）
            for e in self.outgoing(sid, "flow_next"):
                if e.get("handoff_contract"):
                    related_contracts.add(e["handoff_contract"].split("#")[0])
                handoff_flow.append({
                    "skill": e["dst"],
                    "direction": "next_stage_consumer",
                    "artifacts": e.get("artifacts", []),
                    "handoff_contract": e.get("handoff_contract", ""),
                    "triggered": effective_mode in ("contract", "policy", "auto"),
                })
            for e in self.incoming(sid, "flow_next"):
                if e.get("handoff_contract"):
                    related_contracts.add(e["handoff_contract"].split("#")[0])
                handoff_flow.append({
                    "skill": e["src"],
                    "direction": "prev_stage_producer",
                    "artifacts": e.get("artifacts", []),
                    "handoff_contract": e.get("handoff_contract", ""),
                    "triggered": effective_mode in ("contract", "policy", "auto"),
                })

            dom = (self.skills.get(sid) or {}).get("domain")
            for d_info in self.registry.get("domains") or []:
                if d_info.get("id") == dom and d_info.get("contract"):
                    related_contracts.add(d_info["contract"])

        if effective_mode == "internal":
            interface_soft_active: list[dict[str, Any]] = []
            handoff_flow_active: list[dict[str, Any]] = []
            truncation_note = "change_type=internal：已自动截断 soft_ref 与 flow_next 传导（前提：未改公开接口、触发词、交接产物与状态）。"
        else:
            interface_soft_active = interface_soft
            handoff_flow_active = handoff_flow
            truncation_note = (
                "已按边类型分层列出：hard_dep 必同步；soft_ref 仅在改动公开接口时必查；"
                "flow_next 仅在改动交接产物/字段/状态时必查。"
            )

        required_tests = ["python -B tools/skillctl.py check"]
        if any((self.skills.get(s) or {}).get("domain") == "video-recreation" for s in seed_skills):
            required_tests.append("python -B .agents/skills/video-recreation/scripts/sop_lint.py")
        if related_rules or hit_adrs:
            required_tests.append("python -B tools/skillctl.py adr check")

        result = {
            "target": target,
            "kind": kind,
            "identifier": ident,
            "change_type": effective_mode,
            "truncation_note": truncation_note,
            "seed_skills": sorted(seed_skills),
            "must_sync_hard_dep": must_sync_hard,
            "interface_soft_ref": interface_soft_active,
            "handoff_flow_next": handoff_flow_active,
            "related_rules": sorted(set(related_rules)),
            "related_contracts": sorted(related_contracts),
            "related_scripts": sorted(related_scripts),
            "hit_adrs": [
                {
                    "id": a["id"],
                    "title": a.get("title", ""),
                    "rule_summary": a.get("rule_summary", ""),
                    "do_not_change_unless": a.get("do_not_change_unless", []),
                    "file": a.get("_file", ""),
                }
                for a in hit_adrs.values()
            ],
            "required_tests": required_tests,
        }
        if record_receipt:
            self._record_impact_receipt(target, result)
        return result

    def _record_impact_receipt(self, target: str, result: dict[str, Any]) -> None:
        """写入本地影响分析回执，供运行时 Hook Gate E 验证本会话已执行前置影响分析。"""
        try:
            state_dir = self.workspace / "tools" / "skillgov" / ".state"
            state_dir.mkdir(parents=True, exist_ok=True)
            receipt_file = state_dir / "impact_receipts.json"
            data = {}
            if receipt_file.is_file():
                try:
                    data = json.loads(receipt_file.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            now = int(time.time())
            # 清理 24 小时前旧回执
            data = {k: v for k, v in data.items() if isinstance(v, dict) and now - int(v.get("ts", 0)) < 86400}
            keys_to_mark = {self._normalize_any_path(target), target.strip().lower()}
            for a in result.get("hit_adrs") or []:
                aid = a["id"]
                for f in (self.adr_map.get(aid, {}).get("locks") or {}).get("files") or []:
                    if self._normalize_any_path(f) == self._normalize_any_path(target) or result["kind"] in ("adr", "policy_key"):
                        keys_to_mark.add(self._normalize_any_path(f))
            for k in keys_to_mark:
                data[k] = {"ts": now, "target": target, "adrs": [a["id"] for a in result.get("hit_adrs") or []]}
            receipt_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def remove_check(self, skill_id: str) -> dict[str, Any]:
        """删除/废弃前全图引用计数检查（Find All References）。"""
        if skill_id not in self.skills:
            return {"ok": False, "error": f"未在 governance/registry.yaml 中找到 Skill: {skill_id}"}
        blocking_hard = self.incoming(skill_id, "hard_dep")
        in_flow = self.incoming(skill_id, "flow_next")
        out_flow = self.outgoing(skill_id, "flow_next")
        blocking_flow_break = bool(in_flow and out_flow) or bool(out_flow)
        soft_callers = self.incoming(skill_id, "soft_ref")
        rule_refs = self.incoming(skill_id, "rule_applies")
        # 扫描所有 index.yaml 文本引用
        index_refs: list[str] = []
        for root in (self.workspace / ".agents" / "skills", self.global_root / "skills"):
            if not root.is_dir():
                continue
            for idx in sorted(root.glob("*/index.yaml")):
                txt = idx.read_text(encoding="utf-8", errors="replace")
                if skill_id in txt:
                    index_refs.append(str(idx).replace("\\", "/"))

        can_delete = (len(blocking_hard) == 0) and (not blocking_flow_break) and (len(soft_callers) == 0) and (len(index_refs) == 0)
        return {
            "ok": True,
            "skill_id": skill_id,
            "can_safely_remove": can_delete,
            "blocking_hard_dep_in": [{"from": e["src"], "reason": e.get("reason", "")} for e in blocking_hard],
            "flow_chain_impact": {
                "breaks_downstream": blocking_flow_break,
                "upstream_producers": [e["src"] for e in in_flow],
                "downstream_consumers": [{"to": e["dst"], "artifacts": e.get("artifacts", [])} for e in out_flow],
            },
            "soft_ref_callers": [{"from": e["src"], "reason": e.get("reason", "")} for e in soft_callers],
            "rule_references": [e["src"] for e in rule_refs],
            "index_yaml_references": index_refs,
        }

    def export_mermaid(self, domain: str | None = None) -> str:
        lines = ["flowchart LR"]
        selected = {
            sid for sid, sk in self.skills.items()
            if domain is None or sk.get("domain") == domain
        }
        for sid in sorted(selected):
            sk = self.skills[sid]
            safe_id = sid.replace("-", "_")
            label = f"{sid} ({sk.get('layer', 'L3')})"
            lines.append(f'    {safe_id}["{label}"]')
        arrow_map = {
            "hard_dep": "==>|hard_dep|",
            "soft_ref": "-.->|soft_ref|",
            "flow_next": "-->|flow_next|",
        }
        for e in self.edges:
            if e["type"] not in arrow_map:
                continue
            if e["src"] in selected and (domain is None or e["dst"] in selected or e["dst"] in self.skills):
                s = e["src"].replace("-", "_")
                d = e["dst"].replace("-", "_")
                if e["dst"] not in selected and e["dst"] in self.skills:
                    lines.append(f'    {d}["{e["dst"]} (外部域)"]')
                lines.append(f"    {s} {arrow_map[e['type']]} {d}")
        return "\n".join(lines)
