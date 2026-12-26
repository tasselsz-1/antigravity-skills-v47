"""编译头文件（.d.json 接口卡片）与三级懒加载一跳图谱查询（防 AI 通读导致 Token 暴涨）。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path
from typing import Any

from .graph import SkillGraph
from .loader import (
    COMPILED_DIR,
    GLOBAL_CONFIG_ROOT,
    GOV_DIR,
    WORKSPACE_ROOT,
    discover_disk_skills,
    resolve_ref_path,
)

HEADERS_FILE = COMPILED_DIR / "skill_headers.json"


def _load_skill_index_module(
    workspace: Path = WORKSPACE_ROOT,
    global_root: Path = GLOBAL_CONFIG_ROOT,
):
    ws = workspace.resolve()
    gl = global_root.resolve()
    path = ws / "tools" / "skill_index.py"
    if not path.is_file():
        path = Path(__file__).resolve().parent.parent / "skill_index.py"
    spec = importlib.util.spec_from_file_location("agy_skill_index", str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    # 显式绑定隔离双根与索引落点，绝不偷读或写污染生产根
    mod.ROOT = ws
    mod.GLOBAL_CONFIG_ROOT = gl
    mod.SKILL_ROOTS = [ws / ".agents" / "skills", gl / "skills"]
    mod.CACHE = ws / "tools" / ".skill_index"
    mod.SOP_ROUTE = gl / "tools" / "sop_route.py"
    return mod


def _skill_fingerprint(skill_dir: Path) -> str:
    h = hashlib.sha256()
    md_files = sorted(
        p for p in skill_dir.rglob("*.md")
        if ".skill_index" not in p.parts and ".venv" not in p.parts
    )
    for f in md_files:
        rel = f.relative_to(skill_dir).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(f.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:16]


def compile_headers(
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
    rebuild_chunks: bool = True,
) -> dict[str, Any]:
    """将 36 个活跃 Skill 编译为紧凑接口头文件 skill_headers.json，并同步刷新 .skill_index/*.json。"""
    sg = SkillGraph(workspace=workspace, gov_dir=gov_dir, global_root=global_root)
    sidx = _load_skill_index_module(workspace=workspace, global_root=global_root)
    disk_map = {d["id"]: d for d in discover_disk_skills(workspace / ".agents" / "skills", global_root / "skills")}

    headers: dict[str, Any] = {}
    for sid, sk in sorted(sg.skills.items()):
        sk_dir = resolve_ref_path(sk.get("path", ""), workspace, global_root)
        disk_info = disk_map.get(sid)
        chunks_toc: list[dict[str, Any]] = []
        anchors_all: list[str] = []
        fingerprint = ""
        if sk_dir.is_dir():
            fingerprint = _skill_fingerprint(sk_dir)
            idx_data = sidx.build(sk_dir) if rebuild_chunks else sidx.load(sk_dir)
            for c in idx_data.get("chunks") or []:
                c_anchors = c.get("anchors") or []
                anchors_all.extend(c_anchors)
                chunks_toc.append({
                    "id": c["id"],
                    "file": c["file"],
                    "leaf": c["leaf"],
                    "bytes": c["bytes"],
                    "anchors": c_anchors,
                })
        pub = sk.get("public_interface") or {}
        rels = sk.get("relations") or {}
        headers[sid] = {
            "id": sid,
            "scope": sk.get("scope", "workspace"),
            "domain": sk.get("domain", ""),
            "layer": sk.get("layer", "L3"),
            "status": sk.get("status", "active"),
            "summary": pub.get("summary", ""),
            "triggers": (disk_info or {}).get("triggers", []),
            "inputs": pub.get("inputs", []),
            "outputs": pub.get("outputs", []),
            "cli_entry": pub.get("cli_entry", ""),
            "state_in": pub.get("state_in", []),
            "state_out": pub.get("state_out", []),
            "hard_dep": [x["target"] if isinstance(x, dict) else str(x) for x in rels.get("hard_dep") or []],
            "soft_ref": [x["target"] if isinstance(x, dict) else str(x) for x in rels.get("soft_ref") or []],
            "flow_next": [
                {
                    "target": x["target"],
                    "artifacts": x.get("artifacts", []),
                    "handoff_contract": x.get("handoff_contract", ""),
                }
                for x in rels.get("flow_next") or []
                if isinstance(x, dict)
            ],
            "policy_lock": rels.get("policy_lock") or [],
            "anchors": sorted(set(anchors_all)),
            "chunk_count": len(chunks_toc),
            "toc_preview": chunks_toc[:12],
            "sha16": fingerprint,
        }

    compiled_dir = gov_dir / ".compiled"
    compiled_dir.mkdir(parents=True, exist_ok=True)
    out = {"schema": 1, "skill_count": len(headers), "headers": headers}
    (compiled_dir / "skill_headers.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 同步编译纯 JSON 锁表供全局 Hook Gate E（纯标准库、毫秒级零依赖读取）
    locked_files: dict[str, list[dict[str, Any]]] = {}
    for adr in sg.adrs:
        if adr.get("status") != "accepted":
            continue
        entry = {
            "id": adr.get("id", ""),
            "title": adr.get("title", ""),
            "rule_summary": adr.get("rule_summary", ""),
            "do_not_change_unless": adr.get("do_not_change_unless") or [],
            "file": adr.get("_file", ""),
        }
        for raw_f in (adr.get("locks") or {}).get("files") or []:
            norm_f = str(resolve_ref_path(str(raw_f), workspace, global_root)).replace("\\", "/").lower()
            locked_files.setdefault(norm_f, []).append(entry)
    (compiled_dir / "adr_locks.json").write_text(
        json.dumps({"schema": 1, "locked_files": locked_files}, ensure_ascii=True, indent=2),
        encoding="utf-8",
    )
    return out


def load_compiled_headers(
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    fp = gov_dir / ".compiled" / "skill_headers.json"
    if not fp.is_file():
        return compile_headers(workspace, gov_dir, global_root, rebuild_chunks=True)
    return json.loads(fp.read_text(encoding="utf-8"))


def _tokenize(query: str) -> list[str]:
    raw = re.split(r"[\s,，、/|+]+", query.strip().lower())
    return [t for t in raw if t]


def query_skills(
    query_text: str,
    budget_bytes: int = 4500,
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    """Tier-0 一跳图谱懒加载查询：目标精准块 + hard_dep 关联块 + soft_ref/flow_next 头文件接口 + ADR 红线。"""
    sg = SkillGraph(workspace=workspace, gov_dir=gov_dir, global_root=global_root)
    compiled = load_compiled_headers(workspace, gov_dir, global_root)
    headers = compiled.get("headers") or {}
    sidx = _load_skill_index_module(workspace=workspace, global_root=global_root)
    tokens = _tokenize(query_text)
    q_low = query_text.strip().lower()

    # 1. 评分选出 Top 目标 Skill
    scored_skills: list[tuple[int, str]] = []
    for sid, h in headers.items():
        score = 0
        if q_low == sid.lower():
            score += 100
        elif q_low in sid.lower():
            score += 40
        for trig in h.get("triggers") or []:
            tl = trig.lower()
            if tl == q_low:
                score += 90
            elif tl in q_low or q_low in tl:
                score += 35
        hay = " ".join([
            sid,
            h.get("domain", ""),
            h.get("summary", ""),
            " ".join(h.get("inputs") or []),
            " ".join(h.get("outputs") or []),
        ]).lower()
        for t in tokens:
            if t in sid.lower():
                score += 20
            if t in hay:
                score += 10
        if score > 0:
            scored_skills.append((score, sid))

    # 2. 若头文件层未直接高分命中，兜底扫分块索引文本
    chunk_hits_by_skill: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    candidate_ids = [sid for _, sid in sorted(scored_skills, reverse=True)[:6]] or list(headers.keys())
    for sid in candidate_ids:
        sk = sg.skills.get(sid)
        if not sk:
            continue
        sk_dir = resolve_ref_path(sk.get("path", ""), workspace, global_root)
        if not sk_dir.is_dir():
            continue
        idx = sidx.load(sk_dir)
        for c in idx.get("chunks") or []:
            tl = (c.get("title") or "").lower()
            tx = c.get("text_lc") or ""
            cscore = 0
            for t in tokens:
                if t in tl:
                    cscore += 8
                elif t in tx:
                    cscore += 2
            if cscore > 0:
                chunk_hits_by_skill.setdefault(sid, []).append((cscore, c))
                if not any(s == sid for _, s in scored_skills):
                    scored_skills.append((cscore, sid))

    scored_skills.sort(key=lambda x: (-x[0], x[1]))
    top_skills = [sid for _, sid in scored_skills[:2]]

    targets_out: list[dict[str, Any]] = []
    hard_dep_out: list[dict[str, Any]] = []
    interface_only_out: list[dict[str, Any]] = []
    adr_alerts: dict[str, dict[str, Any]] = {}
    recommended_read_ids: list[str] = []

    seen_hard: set[str] = set()
    seen_iface: set[str] = set()

    for sid in top_skills:
        h = headers.get(sid, {})
        ch_list = sorted(chunk_hits_by_skill.get(sid, []), key=lambda x: (-x[0], x[1]["id"]))[:3]
        if not ch_list and h.get("toc_preview"):
            # 无关键词细块命中时，默认推荐首块（SKILL/CARD 核心概述）
            top_chunks = [
                {"id": c["id"], "file": c["file"], "leaf": c["leaf"], "bytes": c["bytes"]}
                for c in h["toc_preview"][:2]
            ]
        else:
            top_chunks = [
                {"id": c["id"], "file": c["file"], "leaf": c["leaf"], "bytes": c["bytes"]}
                for _, c in ch_list
            ]
        for c in top_chunks:
            if c["id"] not in recommended_read_ids:
                recommended_read_ids.append(c["id"])

        targets_out.append({
            "id": sid,
            "layer": h.get("layer"),
            "domain": h.get("domain"),
            "summary": h.get("summary"),
            "inputs": h.get("inputs", []),
            "outputs": h.get("outputs", []),
            "matched_chunks": top_chunks,
        })

        # ADR 红线聚合
        for aid in h.get("policy_lock") or []:
            adr = sg.adr_map.get(aid)
            if adr and adr.get("status") == "accepted":
                adr_alerts[aid] = {
                    "id": aid,
                    "title": adr.get("title", ""),
                    "rule_summary": adr.get("rule_summary", ""),
                }

        # hard_dep：带回推荐块（强关联不可遗漏）
        for dep in h.get("hard_dep") or []:
            if dep in seen_hard or dep in top_skills:
                continue
            seen_hard.add(dep)
            dh = headers.get(dep, {})
            d_chunks = (dh.get("toc_preview") or [])[:2]
            hard_dep_out.append({
                "id": dep,
                "relation": "hard_dep",
                "summary": dh.get("summary", ""),
                "recommended_chunks": [{"id": c["id"], "leaf": c["leaf"], "bytes": c["bytes"]} for c in d_chunks],
            })
            if d_chunks and d_chunks[0]["id"] not in recommended_read_ids:
                recommended_read_ids.append(d_chunks[0]["id"])

        # soft_ref & flow_next：只给头文件接口摘要，绝不展开正文
        for ref in h.get("soft_ref") or []:
            if ref in seen_iface or ref in top_skills or ref in seen_hard:
                continue
            seen_iface.add(ref)
            rh = headers.get(ref, {})
            interface_only_out.append({
                "id": ref,
                "relation": "soft_ref (仅接口摘要, 禁通读)",
                "summary": rh.get("summary", ""),
                "inputs": rh.get("inputs", []),
                "outputs": rh.get("outputs", []),
                "cli_entry": rh.get("cli_entry", ""),
            })
        for fn in h.get("flow_next") or []:
            tgt = fn["target"]
            if tgt in seen_iface or tgt in top_skills:
                continue
            seen_iface.add(tgt)
            fh = headers.get(tgt, {})
            interface_only_out.append({
                "id": tgt,
                "relation": "flow_next (SOP交接签名, 禁通读)",
                "handoff_artifacts": fn.get("artifacts", []),
                "handoff_contract": fn.get("handoff_contract", ""),
                "summary": fh.get("summary", ""),
            })

    return {
        "query": query_text,
        "budget_bytes": budget_bytes,
        "targets": targets_out,
        "hard_dep_must_check": hard_dep_out,
        "neighbors_interface_only": interface_only_out,
        "adr_alerts": list(adr_alerts.values()),
        "next_read_cmd": (
            f"python -B tools/skillctl.py read {' '.join(recommended_read_ids[:4])}"
            if recommended_read_ids else ""
        ),
    }


def format_query_text(res: dict[str, Any], budget_bytes: int = 4500) -> str:
    """将 Tier-0 查询结果格式化为紧凑低 Token 文本，严格遵守 budget_bytes。"""
    lines: list[str] = [f"=== skillctl query: {res['query']} ==="]
    if not res["targets"]:
        lines.append("未命中任何 Skill。建议用 `python -B tools/skillctl.py inventory` 查看全部 36 个活跃 Skill。")
        return "\n".join(lines)

    if res["adr_alerts"]:
        lines.append("\n[!] 命中 ADR 红线（改动前必须评审，禁迎合绕过）：")
        for a in res["adr_alerts"]:
            lines.append(f"  - {a['id']}: {a['title']}")
            lines.append(f"    要点: {a['rule_summary'][:140]}")

    lines.append("\n[1] 目标 Skill 与精准块：")
    for t in res["targets"]:
        lines.append(f"  * {t['id']} ({t['layer']}/{t['domain']}): {t['summary']}")
        if t["inputs"]:
            lines.append(f"    输入: {', '.join(t['inputs'][:4])}")
        if t["outputs"]:
            lines.append(f"    输出: {', '.join(t['outputs'][:4])}")
        for c in t["matched_chunks"]:
            lines.append(f"    - {c['id']} | {c['file']} :: {c['leaf']} ({c['bytes'] / 1024:.1f}KB)")

    if res["hard_dep_must_check"]:
        lines.append("\n[2] 强关联 hard_dep（按需同步细读以下精准块）：")
        for d in res["hard_dep_must_check"]:
            cids = ", ".join(f"{c['id']}({c['leaf']})" for c in d["recommended_chunks"])
            lines.append(f"  * {d['id']}: {d['summary']}")
            if cids:
                lines.append(f"    推荐块: {cids}")

    if res["neighbors_interface_only"]:
        lines.append("\n[3] 弱关联/SOP推进邻居（头文件 .d.json 签名，无需通读正文）：")
        for n in res["neighbors_interface_only"]:
            lines.append(f"  * {n['id']} [{n['relation']}]: {n['summary']}")
            if n.get("handoff_artifacts"):
                lines.append(f"    交接产物: {', '.join(n['handoff_artifacts'][:4])}")
            elif n.get("cli_entry"):
                lines.append(f"    CLI入口: {n['cli_entry']}")

    if res["next_read_cmd"]:
        lines.append(f"\n[下一步 1 次批量取块] {res['next_read_cmd']}")

    text = "\n".join(lines)
    encoded = text.encode("utf-8")
    if len(encoded) > budget_bytes:
        cut = encoded[: max(200, budget_bytes - 80)].decode("utf-8", errors="ignore")
        return cut + "\n... (已按 budget_bytes 截断，请缩小关键词或使用 skillctl read 精确取块)"
    return text


def read_chunks(
    chunk_ids: list[str],
    max_bytes: int = 24000,
    workspace: Path = WORKSPACE_ROOT,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> int:
    sidx = _load_skill_index_module(workspace=workspace, global_root=global_root)
    return int(sidx.cmd_read(chunk_ids, max_bytes))
