"""漫剧流程（Manju Workflow）全域代码树编译、分页高召回闭包与作用域影响分析引擎。"""
from __future__ import annotations

import ast
import datetime as _dt
import glob as _glob
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .compiler import _load_skill_index_module, compile_headers, load_compiled_headers
from .graph import SkillGraph
from .loader import (
    GLOBAL_CONFIG_ROOT,
    GOV_DIR,
    WORKSPACE_ROOT,
    load_yaml_file,
    norm_rel_posix,
    resolve_ref_path,
)

CODE_TREE_FILENAME = "code_tree.json"
DEFAULT_CONTEXT_BUDGET = 12000


def _sha16_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()[:16]


def _canonical_ref(raw: str, workspace: Path, global_root: Path) -> str:
    """规范化引用路径展示形式（保留 global: 前缀，工作区路径转 posix 相对路径）。"""
    s = (raw or "").strip().replace("\\", "/")
    if s.startswith("global:"):
        sub = s[len("global:"):].lstrip("/")
        if sub.startswith(("skills/", "hooks/", "tools/", "docs/", "plugins/", "GEMINI.md")):
            return f"global:{sub}"
        return f"global:skills/{sub}"
    p = Path(s)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(workspace.resolve()).as_posix()
        except Exception:
            try:
                return "global:" + p.resolve().relative_to(global_root.resolve()).as_posix()
            except Exception:
                return str(p).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _expand_ref_paths(raw: str, workspace: Path, global_root: Path) -> list[tuple[str, Path]]:
    """展开精确路径或通配符路径，返回 [(canonical_ref, abs_path), ...]。"""
    s = (raw or "").strip()
    if not s:
        return []
    has_glob = any(ch in s for ch in ("*", "?", "["))
    if not has_glob:
        p = resolve_ref_path(s, workspace, global_root)
        return [(_canonical_ref(s, workspace, global_root), p)] if p.exists() else []

    if s.startswith("global:"):
        sub = s[len("global:"):].lstrip("/\\")
        base_pattern = str(global_root / sub)
    else:
        base_pattern = str(workspace / s)
    matched: list[tuple[str, Path]] = []
    for m in sorted(_glob.glob(base_pattern, recursive=True)):
        mp = Path(m).resolve()
        if mp.is_file():
            matched.append((_canonical_ref(str(mp), workspace, global_root), mp))
    return matched


def _scan_python_ast(path: Path, workspace: Path, global_root: Path) -> dict[str, Any]:
    """轻量纯标准库 AST 扫描：提取顶层类/函数、CLI 子命令、关键 flags 与静态 import 模块。"""
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except Exception as exc:
        return {
            "parse_error": str(exc),
            "symbols": [],
            "cli_subcommands": [],
            "cli_flags": [],
            "raw_imports": [],
            "line_count": 0,
        }

    symbols: list[dict[str, Any]] = []
    cli_subcommands: list[str] = []
    cli_flags: list[str] = []
    raw_imports: list[str] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append({
                "name": node.name,
                "kind": "def",
                "lineno": node.lineno,
                "end_lineno": getattr(node, "end_lineno", node.lineno),
            })
        elif isinstance(node, ast.ClassDef):
            methods = [
                {
                    "name": m.name,
                    "lineno": m.lineno,
                    "end_lineno": getattr(m, "end_lineno", m.lineno),
                }
                for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("__")
            ]
            symbols.append({
                "name": node.name,
                "kind": "class",
                "lineno": node.lineno,
                "end_lineno": getattr(node, "end_lineno", node.lineno),
                "methods": methods[:20],
            })

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                raw_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            prefix = "." * int(node.level or 0)
            raw_imports.append(f"{prefix}{mod}")
            if node.level:
                for alias in node.names:
                    raw_imports.append(f"{prefix}{mod}.{alias.name}" if mod else f"{prefix}{alias.name}")
        elif isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if fn_name == "add_parser" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                cli_subcommands.append(node.args[0].value)
            elif fn_name == "add_argument":
                for arg in node.args[:2]:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("-"):
                        cli_flags.append(arg.value)

    resolved_imports: list[str] = []
    cur_dir = path.parent
    for imp in sorted(set(raw_imports)):
        cand = _resolve_import_to_file(imp, cur_dir, workspace, global_root)
        if cand is not None:
            ref = _canonical_ref(str(cand), workspace, global_root)
            if ref not in resolved_imports:
                resolved_imports.append(ref)

    return {
        "parse_error": "",
        "symbols": symbols,
        "cli_subcommands": sorted(set(cli_subcommands)),
        "cli_flags": sorted(set(cli_flags))[:30],
        "resolved_imports": resolved_imports,
        "line_count": len(src.splitlines()),
    }


def _resolve_import_to_file(imp: str, cur_dir: Path, workspace: Path, global_root: Path) -> Path | None:
    """将 Python import 名解析为工作区或全局仓内的真实 .py 文件（跳过第三方包与标准库）。"""
    if not imp:
        return None
    if imp.startswith("."):
        dots = len(imp) - len(imp.lstrip("."))
        tail = imp[dots:]
        base = cur_dir
        for _ in range(max(0, dots - 1)):
            base = base.parent
        rel_parts = [p for p in tail.split(".") if p]
        candidates = [
            base.joinpath(*rel_parts).with_suffix(".py") if rel_parts else base / "__init__.py",
            base.joinpath(*rel_parts, "__init__.py") if rel_parts else base / "__init__.py",
        ]
    else:
        rel_parts = [p for p in imp.split(".") if p]
        if not rel_parts:
            return None
        search_bases = [
            workspace,
            workspace / "tools",
            cur_dir,
            global_root,
            global_root / "tools",
        ]
        candidates = []
        for sb in search_bases:
            candidates.append(sb.joinpath(*rel_parts).with_suffix(".py"))
            candidates.append(sb.joinpath(*rel_parts, "__init__.py"))

    ws_res = workspace.resolve()
    gl_res = global_root.resolve()
    for c in candidates:
        try:
            cr = c.resolve()
        except Exception:
            continue
        if not cr.is_file():
            continue
        if ".venv" in cr.parts or "__pycache__" in cr.parts:
            continue
        if _is_under(cr, ws_res) or _is_under(cr, gl_res):
            return cr
    return None


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def compile_code_tree(
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    """将 governance/manju_tree.yaml + registry.yaml + AST 编译为 governance/.compiled/code_tree.json。"""
    ws = workspace.resolve()
    gov = gov_dir.resolve()
    gl = global_root.resolve()

    warnings: list[dict[str, Any]] = []
    global_root_missing = not (gl.is_dir() and (gl / "skills").is_dir())
    if global_root_missing:
        warnings.append({
            "code": "GLOBAL_ROOT_MISSING",
            "message": f"全局技能根缺失或不可访问: {gl / 'skills'}（跨仓动漫/全局 Skill 与 Hook 闭包将不完整）",
        })

    tree_yaml_path = gov / "manju_tree.yaml"
    if not tree_yaml_path.is_file():
        warnings.append({
            "code": "MANJU_TREE_MISSING",
            "message": f"未找到代码树清单: {tree_yaml_path}",
        })
        out = {
            "schema": 1,
            "tree_id": "manju",
            "title": "漫剧流程代码树（未配置）",
            "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "workspace_root": str(ws),
            "global_root": str(gl),
            "global_root_missing": global_root_missing,
            "warnings": warnings,
            "pillars": [],
            "domains": [],
            "scoped_params": {},
            "nodes": {},
            "file_fingerprints": {},
            "file_ast": {},
            "static_import_edges": [],
            "dynamic_edges": [],
            "missing_files": [],
            "missing_anchors": [],
            "unresolved_dynamic_edges": [],
        }
        compiled_dir = gov / ".compiled"
        compiled_dir.mkdir(parents=True, exist_ok=True)
        (compiled_dir / CODE_TREE_FILENAME).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    raw = load_yaml_file(tree_yaml_path) or {}
    sg = SkillGraph(workspace=ws, gov_dir=gov, global_root=gl)
    compiled_headers = load_compiled_headers(workspace=ws, gov_dir=gov, global_root=gl)
    headers = compiled_headers.get("headers") or {}

    file_fingerprints: dict[str, str] = {}
    file_ast: dict[str, dict[str, Any]] = {}
    missing_files: list[dict[str, Any]] = []
    missing_anchors: list[dict[str, Any]] = []
    unresolved_dynamic_edges: list[dict[str, Any]] = []
    static_import_edges: list[dict[str, Any]] = []
    all_dynamic_edges: list[dict[str, Any]] = []

    def _record_file(ref_raw: str, node_id: str, role: str) -> tuple[str, Path | None]:
        canon = _canonical_ref(ref_raw, ws, gl)
        abs_p = resolve_ref_path(ref_raw, ws, gl)
        if not abs_p.exists():
            missing_files.append({"node_id": node_id, "role": role, "path": canon})
            return canon, None
        if abs_p.is_file():
            file_fingerprints[canon] = _sha16_file(abs_p)
            if abs_p.suffix == ".py" and canon not in file_ast:
                ast_info = _scan_python_ast(abs_p, ws, gl)
                file_ast[canon] = ast_info
                for dst_ref in ast_info.get("resolved_imports") or []:
                    static_import_edges.append({"src": canon, "dst": dst_ref, "kind": "static_import"})
        return canon, abs_p

    # 记录 manju_tree.yaml 与 registry.yaml 自身指纹
    file_fingerprints["governance/manju_tree.yaml"] = _sha16_file(tree_yaml_path)
    reg_p = gov / "registry.yaml"
    if reg_p.is_file():
        file_fingerprints["governance/registry.yaml"] = _sha16_file(reg_p)

    nodes_out: dict[str, dict[str, Any]] = {}
    for raw_node in raw.get("nodes") or []:
        if not isinstance(raw_node, dict) or not raw_node.get("id"):
            continue
        nid = str(raw_node["id"])
        entries_canon: list[str] = []
        tests_canon: list[str] = []
        hit_adrs: dict[str, dict[str, Any]] = {}
        hard_deps: set[str] = set()
        soft_refs: set[str] = set()
        flow_next_items: list[dict[str, Any]] = []
        related_rules: set[str] = set()
        node_anchors: list[str] = []

        for e in raw_node.get("entries") or []:
            canon, abs_p = _record_file(str(e), nid, "entry")
            entries_canon.append(canon)
            if abs_p is not None:
                for adr in sg.adrs_locking_file(abs_p):
                    hit_adrs[adr["id"]] = adr

        for t in raw_node.get("tests") or []:
            canon, _ = _record_file(str(t), nid, "test")
            tests_canon.append(canon)

        # 校验语义锚点
        for anc in raw_node.get("doc_anchors") or []:
            anc_s = str(anc)
            node_anchors.append(anc_s)
            sk_name, _, tok = anc_s.partition("#")
            h = headers.get(sk_name) or {}
            known = set(h.get("anchors") or [])
            if tok and tok not in known:
                missing_anchors.append({"node_id": nid, "anchor": anc_s})

        # 派生 Skill 图谱元数据
        skills_list = [str(s) for s in (raw_node.get("skills") or [])]
        for sid in skills_list:
            sk = sg.skills.get(sid)
            if not sk:
                continue
            sk_dir = resolve_ref_path(sk.get("path", ""), ws, gl)
            sk_md = sk_dir / "SKILL.md"
            if sk_md.is_file():
                sk_canon = _canonical_ref(str(sk_md), ws, gl)
                file_fingerprints[sk_canon] = _sha16_file(sk_md)
                for adr in sg.adrs_locking_file(sk_md):
                    hit_adrs[adr["id"]] = adr
            rels = sk.get("relations") or {}
            for aid in rels.get("policy_lock") or []:
                adr = sg.adr_map.get(str(aid))
                if adr and adr.get("status") == "accepted":
                    hit_adrs[adr["id"]] = adr
            for dep in rels.get("hard_dep") or []:
                tgt = dep["target"] if isinstance(dep, dict) else str(dep)
                if tgt not in skills_list:
                    hard_deps.add(tgt)
            for ref in rels.get("soft_ref") or []:
                tgt = ref["target"] if isinstance(ref, dict) else str(ref)
                if tgt not in skills_list:
                    soft_refs.add(tgt)
            for fn in rels.get("flow_next") or []:
                if isinstance(fn, dict):
                    flow_next_items.append({
                        "from": sid,
                        "target": fn.get("target", ""),
                        "handoff_contract": fn.get("handoff_contract", ""),
                        "artifacts": fn.get("artifacts", []),
                    })
            for re_edge in sg.incoming(sid, "rule_applies"):
                related_rules.add(re_edge["src"])

        # 解析并校验显式动态边
        node_dyn: list[dict[str, Any]] = []
        for de in raw_node.get("dynamic_edges") or []:
            if not isinstance(de, dict):
                continue
            src_raw = str(de.get("src", ""))
            dst_raw = str(de.get("dst", ""))
            kind = str(de.get("kind", "dynamic"))
            note = str(de.get("note", ""))
            src_matches = _expand_ref_paths(src_raw, ws, gl)
            dst_matches = _expand_ref_paths(dst_raw, ws, gl)
            for c_ref, p in src_matches + dst_matches:
                if p.is_file():
                    file_fingerprints[c_ref] = _sha16_file(p)
            resolved_ok = bool(src_matches) and bool(dst_matches)
            edge_obj = {
                "node_id": nid,
                "src": _canonical_ref(src_raw, ws, gl),
                "dst": _canonical_ref(dst_raw, ws, gl),
                "kind": kind,
                "note": note,
                "resolved": resolved_ok,
                "resolved_src": [x[0] for x in src_matches],
                "resolved_dst": [x[0] for x in dst_matches],
            }
            node_dyn.append(edge_obj)
            all_dynamic_edges.append(edge_obj)
            if not resolved_ok:
                unresolved_dynamic_edges.append(edge_obj)

        nodes_out[nid] = {
            "id": nid,
            "pillar": str(raw_node.get("pillar", "")),
            "domain": str(raw_node.get("domain", "")),
            "title": str(raw_node.get("title", "")),
            "status": str(raw_node.get("status", "legacy_mapped")),
            "planned_phase": str(raw_node.get("planned_phase", "")),
            "aliases": [str(a) for a in (raw_node.get("aliases") or [])],
            "action_tags": [str(a) for a in (raw_node.get("action_tags") or [])],
            "skills": skills_list,
            "doc_anchors": node_anchors,
            "entries": entries_canon,
            "tests": tests_canon,
            "consumed_handoffs": [str(c) for c in (raw_node.get("consumed_handoffs") or [])],
            "dynamic_edges": node_dyn,
            "hard_dep_skills": sorted(hard_deps),
            "soft_ref_skills": sorted(soft_refs),
            "flow_next": flow_next_items,
            "related_rules": sorted(related_rules),
            "hit_adrs": [
                {
                    "id": a["id"],
                    "title": a.get("title", ""),
                    "rule_summary": a.get("rule_summary", ""),
                    "do_not_change_unless": a.get("do_not_change_unless", []),
                    "file": a.get("_file", ""),
                }
                for a in sorted(hit_adrs.values(), key=lambda x: x["id"])
            ],
        }

    # 校验 scoped_params 中的 tracked_symbols
    scoped_params_out: dict[str, Any] = {}
    for pid, pspec in (raw.get("scoped_params") or {}).items():
        if not isinstance(pspec, dict):
            continue
        sym_entries: list[dict[str, Any]] = []
        for raw_sym in pspec.get("tracked_symbols") or []:
            f_part, _, s_part = str(raw_sym).rpartition(":")
            if not f_part:
                f_part, s_part = str(raw_sym), ""
            canon, abs_p = _record_file(f_part, f"param:{pid}", "tracked_symbol")
            found_sym = False
            lineno = 0
            if abs_p and abs_p.is_file() and canon in file_ast and s_part:
                for sym in file_ast[canon].get("symbols") or []:
                    if sym["name"] == s_part:
                        found_sym = True
                        lineno = sym["lineno"]
                        break
                    for m in sym.get("methods") or []:
                        if m["name"] == s_part or f"{sym['name']}.{m['name']}" == s_part:
                            found_sym = True
                            lineno = m["lineno"]
                            break
            sym_entries.append({
                "file": canon,
                "symbol": s_part,
                "exists": abs_p is not None,
                "symbol_found": found_sym,
                "lineno": lineno,
            })
        scoped_params_out[str(pid)] = {
            "id": str(pid),
            "title": str(pspec.get("title", "")),
            "domain": str(pspec.get("domain", "")),
            "owner_nodes": [str(x) for x in (pspec.get("owner_nodes") or [])],
            "tracked_symbols": sym_entries,
            "doc_anchors": [str(x) for x in (pspec.get("doc_anchors") or [])],
            "tests": [_canonical_ref(str(t), ws, gl) for t in (pspec.get("tests") or [])],
            "notes": [str(n) for n in (pspec.get("notes") or [])],
        }

    if missing_files:
        warnings.append({
            "code": "MISSING_FILES",
            "message": f"代码树声明了 {len(missing_files)} 个不存在的文件路径（请检查或先落地）",
            "items": missing_files,
        })
    if missing_anchors:
        warnings.append({
            "code": "MISSING_ANCHORS",
            "message": f"代码树声明了 {len(missing_anchors)} 个未命中的文档锚点",
            "items": missing_anchors,
        })
    if unresolved_dynamic_edges:
        warnings.append({
            "code": "UNRESOLVED_DYNAMIC_EDGES",
            "message": f"存在 {len(unresolved_dynamic_edges)} 条未解析的动态边（源或目标路径缺失）",
            "items": [
                {"node_id": e["node_id"], "src": e["src"], "dst": e["dst"], "kind": e["kind"]}
                for e in unresolved_dynamic_edges
            ],
        })

    # 去重静态导入边
    dedup_static = []
    seen_se: set[tuple[str, str]] = set()
    for se in static_import_edges:
        key = (se["src"], se["dst"])
        if key not in seen_se:
            seen_se.add(key)
            dedup_static.append(se)

    out = {
        "schema": 1,
        "tree_id": str(raw.get("tree_id", "manju")),
        "title": str(raw.get("title", "漫剧流程全域代码树")),
        "version": str(raw.get("version", "1.0")),
        "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "workspace_root": str(ws),
        "global_root": str(gl),
        "global_root_missing": global_root_missing,
        "warnings": warnings,
        "pillars": raw.get("pillars") or [],
        "domains": raw.get("domains") or [],
        "scoped_params": scoped_params_out,
        "nodes": nodes_out,
        "file_fingerprints": file_fingerprints,
        "file_ast": file_ast,
        "static_import_edges": dedup_static,
        "dynamic_edges": all_dynamic_edges,
        "missing_files": missing_files,
        "missing_anchors": missing_anchors,
        "unresolved_dynamic_edges": unresolved_dynamic_edges,
    }
    compiled_dir = gov / ".compiled"
    compiled_dir.mkdir(parents=True, exist_ok=True)
    (compiled_dir / CODE_TREE_FILENAME).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def load_code_tree(
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    fp = gov_dir / ".compiled" / CODE_TREE_FILENAME
    if not fp.is_file():
        return compile_code_tree(workspace=workspace, gov_dir=gov_dir, global_root=global_root)
    return json.loads(fp.read_text(encoding="utf-8"))


def check_runtime_health(
    tree_data: dict[str, Any],
    workspace: Path = WORKSPACE_ROOT,
    global_root: Path = GLOBAL_CONFIG_ROOT,
    focus_files: set[str] | None = None,
) -> list[dict[str, Any]]:
    """实时检查全局根存在性、文件指纹陈旧、缺失文件与未解析动态边（零静默忽略）。"""
    ws = workspace.resolve()
    gl = global_root.resolve()
    alerts: list[dict[str, Any]] = []

    if not (gl.is_dir() and (gl / "skills").is_dir()) or tree_data.get("global_root_missing"):
        alerts.append({
            "code": "GLOBAL_ROOT_MISSING",
            "message": f"全局技能根缺失或不可访问: {gl / 'skills'}（跨仓 Skill/脚本闭包可能不完整）",
        })

    fps = tree_data.get("file_fingerprints") or {}
    check_set = set(focus_files or fps.keys())
    check_set.add("governance/manju_tree.yaml")
    stale: list[str] = []
    missing_now: list[str] = []
    for ref in sorted(check_set):
        if ref not in fps:
            continue
        p = resolve_ref_path(ref, ws, gl)
        if not p.is_file():
            missing_now.append(ref)
        else:
            cur_sha = _sha16_file(p)
            if cur_sha != fps[ref]:
                stale.append(ref)

    if stale:
        alerts.append({
            "code": "STALE_FINGERPRINT",
            "message": f"检测到 {len(stale)} 个文件在编译后已变更（请运行 `python -B tools/skillctl.py compile` 刷新索引）: {', '.join(stale[:8])}",
            "files": stale,
        })
    if missing_now:
        alerts.append({
            "code": "MISSING_FILES",
            "message": f"检测到 {len(missing_now)} 个已索引文件当前缺失: {', '.join(missing_now[:8])}",
            "files": missing_now,
        })

    for w in tree_data.get("warnings") or []:
        code = w.get("code", "")
        if code in ("MISSING_FILES", "MISSING_ANCHORS", "UNRESOLVED_DYNAMIC_EDGES", "MANJU_TREE_MISSING"):
            if focus_files is None or code == "MANJU_TREE_MISSING":
                alerts.append(w)
            else:
                # 若指定 focus_files，仅附带与目标相关的缺失/未解析告警（或全局结构告警）
                items = w.get("items") or []
                rel_items = [
                    it for it in items
                    if isinstance(it, dict) and (
                        it.get("path") in focus_files
                        or it.get("src") in focus_files
                        or it.get("dst") in focus_files
                        or it.get("node_id") in focus_files
                    )
                ]
                if rel_items:
                    alerts.append({
                        "code": code,
                        "message": f"{w.get('message', '')} (当前命中 {len(rel_items)} 项)",
                        "items": rel_items,
                    })
    return alerts


def render_tree(
    tree_data: dict[str, Any],
    filter_expr: str = "manju",
    workspace: Path = WORKSPACE_ROOT,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> tuple[str, dict[str, Any]]:
    """渲染漫剧流程全域代码树（或按板块/域/别名过滤的子树）。"""
    f_low = (filter_expr or "manju").strip().lower()
    all_nodes: dict[str, dict[str, Any]] = tree_data.get("nodes") or {}
    pillars = tree_data.get("pillars") or []
    domains = tree_data.get("domains") or []

    show_all = f_low in ("", "manju", "all", "*")
    matched_ids: set[str] = set()
    if show_all:
        matched_ids = set(all_nodes.keys())
    else:
        matched_domains: set[str] = set()
        for d in domains:
            did = str(d.get("id", "")).lower()
            if f_low == did or f_low in did or any(f_low == k.lower() or f_low in k.lower() for k in (d.get("keywords") or [])):
                matched_domains.add(str(d.get("id", "")))
        for nid, node in all_nodes.items():
            hay = " ".join([
                nid,
                node.get("pillar", ""),
                node.get("domain", ""),
                node.get("title", ""),
                " ".join(node.get("aliases") or []),
            ]).lower()
            if f_low in hay or node.get("domain") in matched_domains:
                matched_ids.add(nid)

    alerts = check_runtime_health(tree_data, workspace=workspace, global_root=global_root)
    counts = {"active": 0, "legacy_mapped": 0, "placeholder": 0}
    for nid in matched_ids:
        st = all_nodes[nid].get("status", "legacy_mapped")
        counts[st] = counts.get(st, 0) + 1

    lines: list[str] = [
        f"=== {tree_data.get('title', '漫剧流程代码树')} (filter={filter_expr}) ===",
        f"节点统计: 共 {len(matched_ids)} 个 | active={counts.get('active', 0)} | legacy_mapped={counts.get('legacy_mapped', 0)} | placeholder={counts.get('placeholder', 0)}",
    ]
    if alerts:
        lines.append("\n[!] 运行态告警:")
        for a in alerts:
            lines.append(f"  - [{a.get('code')}] {a.get('message')}")

    pillar_nodes: dict[str, list[dict[str, Any]]] = {}
    for nid, node in all_nodes.items():
        if nid in matched_ids:
            pillar_nodes.setdefault(node.get("pillar", ""), []).append(node)

    for pil in pillars:
        pid = pil.get("id", "")
        pnodes = pillar_nodes.get(pid) or []
        if not pnodes:
            continue
        lines.append(f"\n[{pid}] {pil.get('title', pid)}")
        for idx, nd in enumerate(pnodes):
            branch = "└─" if idx == len(pnodes) - 1 else "├─"
            st = nd.get("status", "legacy_mapped")
            phase = nd.get("planned_phase", "")
            adrs = [a["id"] for a in (nd.get("hit_adrs") or [])]
            tests = nd.get("tests") or []
            dyns = nd.get("dynamic_edges") or []
            tags = [f"[{st}]"]
            if phase:
                tags.append(phase)
            tags.append(f"tests:{len(tests)}" if tests else "tests:none")
            if dyns:
                tags.append(f"dyn:{len(dyns)}")
            if adrs:
                tags.append("ADR:" + ",".join(adrs))
            lines.append(f"  {branch} {nd['id']} {' '.join(tags)}")
            lines.append(f"       {nd.get('title', '')}")
            entries = nd.get("entries") or []
            if entries:
                preview = ", ".join(entries[:4])
                more = f" (+{len(entries) - 4})" if len(entries) > 4 else ""
                lines.append(f"       入口: {preview}{more}")
            if nd.get("doc_anchors"):
                lines.append(f"       锚点: {', '.join(nd['doc_anchors'])}")

    if not matched_ids:
        lines.append(f"\n未匹配到任何节点 (filter={filter_expr})。可用过滤词: manju, core, 0agy, main, kids_anime, libtv, flow, colab, governance")

    payload = {
        "tree_id": tree_data.get("tree_id", "manju"),
        "filter": filter_expr,
        "matched_count": len(matched_ids),
        "status_counts": counts,
        "alerts": alerts,
        "nodes": [all_nodes[nid] for nid in sorted(matched_ids)],
    }
    return "\n".join(lines), payload


# ==============================================================================
# 分页高召回闭包引擎（skillctl context）
# ==============================================================================

def _extract_tokens(text: str) -> list[str]:
    raw = re.split(r"[\s,，、/|+]+", (text or "").strip().lower())
    return [t for t in raw if t]


def _load_contract_handoff_excerpt(
    handoff_ref: str,
    workspace: Path,
    global_root: Path,
) -> tuple[str, str]:
    """读取 governance/contracts/*.yaml#<handoff_key> 对应交接契约段落。"""
    file_part, _, key_part = handoff_ref.partition("#")
    p = resolve_ref_path(file_part, workspace, global_root)
    if not p.is_file():
        return file_part, f"[缺失契约文件: {file_part}]"
    try:
        data = load_yaml_file(p) or {}
    except Exception as exc:
        return file_part, f"[解析契约失败: {exc}]"
    handoffs = data.get("handoffs") or {}
    if key_part and key_part in handoffs:
        snippet = json.dumps({key_part: handoffs[key_part]}, ensure_ascii=False, indent=2)
        return file_part, snippet
    return file_part, json.dumps(data, ensure_ascii=False, indent=2)[:1500]


def _read_skill_anchor_excerpt(
    skill_anchor: str,
    workspace: Path,
    global_root: Path,
    sidx_mod: Any,
    sg: SkillGraph,
) -> tuple[str, str, bool]:
    """读取 skill#anchor 或 skill#01 精准块正文；返回 (resolved_path, excerpt, found)。"""
    sk_name, _, tok = skill_anchor.partition("#")
    sk = sg.skills.get(sk_name)
    if not sk:
        return skill_anchor, f"[未在 registry.yaml 找到 Skill: {sk_name}]", False
    sk_dir = resolve_ref_path(sk.get("path", ""), workspace, global_root)
    if not sk_dir.is_dir():
        return _canonical_ref(sk.get("path", ""), workspace, global_root), f"[Skill 目录缺失: {sk_dir}]", False
    idx = sidx_mod.load(sk_dir)
    chunks = idx.get("chunks") or []
    matched_chunks: list[dict[str, Any]] = []
    if tok:
        if hasattr(sidx_mod, "resolve_chunks"):
            matched_chunks = list(sidx_mod.resolve_chunks(chunks, skill_anchor))
        else:
            for c in chunks:
                if c.get("id") == skill_anchor or tok in (c.get("anchors") or []):
                    matched_chunks.append(c)
                    break
    elif chunks:
        # 无指定锚点时取首个有实质内容的块（跳过纯 frontmatter <400B 块）
        for c in chunks:
            if c.get("leaf") != "(开头)" or len(chunks) == 1:
                matched_chunks = [c]
                break
        if not matched_chunks:
            matched_chunks = [chunks[0]]
    if not matched_chunks:
        return _canonical_ref(str(sk_dir / "SKILL.md"), workspace, global_root), f"[未找到块/锚点: {skill_anchor}]", False
    try:
        parts: list[str] = []
        first_file = matched_chunks[0]["file"]
        for c in matched_chunks:
            lines, a, b = sidx_mod.locate(sk_dir, c)
            body_lines = [f"{i + 1}: {lines[i]}" for i in range(a, b)]
            header = f"# {c['id']} | {c['file']} (L{a + 1}-L{b}) :: {c['title']}\n"
            parts.append(header + "\n".join(body_lines))
        rel_doc = _canonical_ref(str(sk_dir / first_file), workspace, global_root)
        return rel_doc, "\n\n".join(parts), True
    except Exception as exc:
        return _canonical_ref(str(sk_dir / "SKILL.md"), workspace, global_root), f"[读取块失败: {exc}]", False


def _format_code_file_excerpt(
    canon_path: str,
    abs_path: Path,
    ast_info: dict[str, Any] | None,
) -> str:
    """为代码或文档入口生成高信息密度摘要（AST 符号行号 + CLI 参数 + 静态导入）。"""
    if not abs_path.is_file():
        return f"[缺失文件: {canon_path}]"
    if abs_path.suffix != ".py":
        txt_lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        head = "\n".join(f"{i + 1}: {ln}" for i, ln in enumerate(txt_lines[:45]))
        more = f"\n... (共 {len(txt_lines)} 行，可用 read_file 精确读取后续行)" if len(txt_lines) > 45 else ""
        return head + more

    info = ast_info or {}
    lines: list[str] = [f"文件: {canon_path} ({info.get('line_count', '?')}L)"]
    if info.get("parse_error"):
        lines.append(f"AST 解析告警: {info['parse_error']}")
    if info.get("cli_subcommands"):
        lines.append(f"CLI 子命令: {', '.join(info['cli_subcommands'])}")
    if info.get("cli_flags"):
        lines.append(f"关键 CLI 参数: {', '.join(info['cli_flags'][:18])}")
    if info.get("resolved_imports"):
        lines.append(f"仓内静态依赖: {', '.join(info['resolved_imports'])}")
    syms = info.get("symbols") or []
    if syms:
        lines.append("顶层符号 (AST):")
        for s in syms[:25]:
            if s["kind"] == "class":
                m_names = ", ".join(f"{m['name']}:L{m['lineno']}" for m in (s.get("methods") or [])[:10])
                extra = f" -> [{m_names}]" if m_names else ""
                lines.append(f"  - class {s['name']} (L{s['lineno']}-L{s['end_lineno']}){extra}")
            else:
                lines.append(f"  - def {s['name']} (L{s['lineno']}-L{s['end_lineno']})")
        if len(syms) > 25:
            lines.append(f"  ... (+{len(syms) - 25} 个符号，可用 code_outline.py outline {canon_path} 查看)")
    return "\n".join(lines)


_MUTUALLY_EXCLUSIVE_DOMAINS: frozenset[str] = frozenset({"remake_0agy", "remake_main", "kids_anime"})


def _keyword_matches_query(kw: str, q_low: str) -> bool:
    """ASCII 关键词按字母数字词边界匹配，避免 workflow->flow / score->core / address->adr 裸子串误锁。"""
    kl = str(kw or "").strip().lower()
    if not kl:
        return False
    if kl.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(kl)}(?![a-z0-9])", q_low) is not None
    return kl in q_low


def _format_unittest_cmd(test_ref: str, ws: Path, gl: Path) -> str:
    """将工作区或 global: 测试路径转为可直接执行的 unittest 命令。"""
    s = str(test_ref or "").strip()
    if s.startswith("global:"):
        p = resolve_ref_path(s, ws, gl)
        return f'python -B -m unittest discover -s "{p.parent}" -p "{p.name}"'
    return f"python -B -m unittest {s}"


def _match_domains_and_nodes(
    tree_data: dict[str, Any],
    query_text: str,
) -> dict[str, Any]:
    """先锁域再排动作：防止跨业务串台，裸动作未指定域时显式返回歧义列表。"""
    q_raw = (query_text or "").strip()
    q_low = q_raw.lower()
    tokens = _extract_tokens(q_raw)
    nodes: dict[str, dict[str, Any]] = tree_data.get("nodes") or {}
    domains: list[dict[str, Any]] = tree_data.get("domains") or []

    # 1. 精确节点 ID 命中
    if q_raw in nodes:
        nd = nodes[q_raw]
        return {
            "status": "ok",
            "locked_domains": [nd["domain"]],
            "matched_nodes": [q_raw],
            "ambiguities": [],
            "match_mode": "exact_node_id",
        }

    # 2. 域关键词锁定（ASCII 词边界 + 非 ASCII 子串；按长度降序，优先强域词）
    domain_scores: dict[str, int] = {}
    domain_hits: dict[str, list[str]] = {}
    for d in domains:
        did = str(d.get("id", ""))
        score = 0
        hits: list[str] = []
        if q_low == did.lower():
            score += 100
            hits.append(did)
        for kw in sorted((d.get("keywords") or []), key=len, reverse=True):
            kl = str(kw).lower()
            if not kl:
                continue
            # 同一域内若更长关键词已命中并包含当前短词（如 "复刻主链" 已包含 "主链"），不再重复加分
            if any(kl in prev.lower() for prev in hits):
                continue
            if _keyword_matches_query(kl, q_low):
                score += 20 + min(len(kl), 12)
                hits.append(str(kw))
        if score > 0:
            domain_scores[did] = score
            domain_hits[did] = hits

    # 域防串台策略：互斥业务线（remake_0agy / remake_main / kids_anime）绝不静默混入同一闭包
    locked_domains: list[str] = []
    if domain_scores:
        ordered_doms = sorted(domain_scores.items(), key=lambda x: (-x[1], x[0]))
        excl_hits = [(d, sc) for d, sc in ordered_doms if d in _MUTUALLY_EXCLUSIVE_DOMAINS]
        if len(excl_hits) >= 2:
            top_ex_d, top_ex_sc = excl_hits[0]
            sec_ex_d, sec_ex_sc = excl_hits[1]
            if top_ex_sc < sec_ex_sc * 1.5:
                amb = []
                for d, sc in excl_hits:
                    dom_nodes = [nd for nd in nodes.values() if nd.get("domain") == d]
                    top_nd = dom_nodes[0] if dom_nodes else {"id": d, "title": d}
                    amb.append({
                        "domain": d,
                        "top_node": top_nd["id"],
                        "title": top_nd["title"],
                        "score": sc,
                        "suggested_cmd": f'python -B tools/skillctl.py context "{d} {q_raw}"',
                    })
                return {
                    "status": "ambiguous",
                    "locked_domains": [],
                    "matched_nodes": [],
                    "ambiguities": amb,
                    "match_mode": "ambiguous_exclusive_domains",
                }
            locked_domains = [
                d for d, _ in ordered_doms
                if d not in _MUTUALLY_EXCLUSIVE_DOMAINS or d == top_ex_d
            ]
        else:
            locked_domains = [d for d, _ in ordered_doms]

    primary_domain = locked_domains[0] if locked_domains else ""

    def _score_node(nd: dict[str, Any]) -> int:
        s = 0
        nid_l = nd["id"].lower()
        title_l = nd.get("title", "").lower()
        aliases_l = [a.lower() for a in (nd.get("aliases") or [])]
        tags_l = [a.lower() for a in (nd.get("action_tags") or [])]
        skills_l = [a.lower() for a in (nd.get("skills") or [])]
        entries_l = " ".join(nd.get("entries") or []).lower()

        if primary_domain and nd.get("domain") == primary_domain:
            s += 25
        if q_low in aliases_l or q_low == nid_l:
            s += 120
        for al in aliases_l:
            if al and _keyword_matches_query(al, q_low):
                s += 35 + min(len(al), 10)
        for tok in tokens:
            if tok in aliases_l:
                s += 45
            elif any(_keyword_matches_query(tok, al) for al in aliases_l):
                s += 22
            if tok in tags_l:
                s += 40
            if _keyword_matches_query(tok, title_l):
                s += 20
            if _keyword_matches_query(tok, nid_l):
                s += 25
            if any(_keyword_matches_query(tok, sk) for sk in skills_l):
                s += 18
            if _keyword_matches_query(tok, entries_l):
                s += 12
        return s

    if locked_domains:
        if primary_domain in _MUTUALLY_EXCLUSIVE_DOMAINS:
            cand_nodes = [nd for nd in nodes.values() if nd.get("domain") == primary_domain]
            locked_domains = [primary_domain]
        else:
            cand_nodes = [nd for nd in nodes.values() if nd.get("domain") in locked_domains]
        scored = [(_score_node(nd), nd["id"]) for nd in cand_nodes]
        scored.sort(key=lambda x: (-x[0], x[1]))
        if scored and scored[0][0] > 25:
            top_score = scored[0][0]
            selected = [nid for sc, nid in scored if sc >= max(26, int(top_score * 0.65))][:3]
        else:
            selected = [nd["id"] for nd in cand_nodes[:4]]
        return {
            "status": "ok",
            "locked_domains": locked_domains,
            "domain_hits": domain_hits,
            "matched_nodes": selected,
            "ambiguities": [],
            "match_mode": "domain_locked",
        }

    # 3. 零域词命中 -> 跨所有节点检查动作词，若命中 >=2 个域则返回歧义清单（严禁乱猜串台！）
    all_scored = [(_score_node(nd), nd) for nd in nodes.values()]
    all_scored = [(sc, nd) for sc, nd in all_scored if sc > 0]
    all_scored.sort(key=lambda x: (-x[0], x[1]["id"]))
    if not all_scored:
        return {
            "status": "not_found",
            "locked_domains": [],
            "matched_nodes": [],
            "ambiguities": [],
            "match_mode": "none",
        }
    hit_domains_order: list[str] = []
    by_dom: dict[str, list[dict[str, Any]]] = {}
    for sc, nd in all_scored:
        d = nd["domain"]
        if d not in by_dom:
            hit_domains_order.append(d)
            by_dom[d] = []
        by_dom[d].append({"node_id": nd["id"], "title": nd["title"], "score": sc})

    if len(hit_domains_order) >= 2:
        amb = []
        for d in hit_domains_order:
            top_nd = by_dom[d][0]
            amb.append({
                "domain": d,
                "top_node": top_nd["node_id"],
                "title": top_nd["title"],
                "suggested_cmd": f'python -B tools/skillctl.py context "{d} {q_raw}"',
            })
        return {
            "status": "ambiguous",
            "locked_domains": [],
            "matched_nodes": [],
            "ambiguities": amb,
            "match_mode": "cross_domain_ambiguous",
        }

    only_dom = hit_domains_order[0]
    top_sc = all_scored[0][0]
    selected = [nd["id"] for sc, nd in all_scored if sc >= max(1, int(top_sc * 0.65))][:3]
    return {
        "status": "ok",
        "locked_domains": [only_dom],
        "matched_nodes": selected,
        "ambiguities": [],
        "match_mode": "unique_action_domain",
    }


def _split_body_to_chunks(text: str, max_bytes: int) -> list[str]:
    """将超长单条正文按换行安全切分为连续页片（零静默截断）。"""
    enc = text.encode("utf-8")
    if len(enc) <= max_bytes:
        return [text]
    out: list[str] = []
    cur_lines: list[str] = []
    cur_bytes = 0
    for ln in text.splitlines():
        ln_b = len((ln + "\n").encode("utf-8"))
        if cur_lines and cur_bytes + ln_b > max_bytes:
            out.append("\n".join(cur_lines))
            cur_lines = [ln]
            cur_bytes = ln_b
        else:
            cur_lines.append(ln)
            cur_bytes += ln_b
    if cur_lines:
        out.append("\n".join(cur_lines))
    return out or [text]


def _paginate_closure(
    header_builder: Any,
    must_read_items: list[dict[str, Any]],
    budget_bytes: int,
) -> tuple[list[str], list[dict[str, Any]]]:
    """两轮精确分页：Page 1 必含 100% 完整 Must-Read 目录与告警，正文跨页顺延且绝不静默截断。"""
    eff_budget = max(2500, int(budget_bytes))

    # 第 1 轮：用占位页码估算 Page 1 目录头字节数
    for it in must_read_items:
        it["pages"] = [99]
        it["page"] = 99
    est_header = header_builder(must_read_items, total_pages=99)
    est_header_bytes = len(est_header.encode("utf-8"))

    # 为每个 Must-Read 条目构造渲染块（若单条超单页预算则按行切分）
    per_page_body_cap = max(1200, eff_budget - 400)
    page1_rem = max(0, eff_budget - est_header_bytes - 160)

    pages_blocks: list[list[str]] = [[]]  # index 0 = Page 1 body blocks
    cur_page = 1
    cur_used = 0
    cur_cap = page1_rem

    for it in must_read_items:
        title_line = f"--- [{it['index']}] {it['kind']} | {it['path']} :: {it['symbol_or_anchor']} ---\n原因: {it['reason']}\n"
        raw_body = it.get("content", "")
        pieces = _split_body_to_chunks(raw_body, max(800, per_page_body_cap - len(title_line.encode("utf-8")) - 40))
        item_pages: list[int] = []
        for p_idx, piece in enumerate(pieces):
            suffix = f" (续 {p_idx + 1}/{len(pieces)})" if len(pieces) > 1 else ""
            block = f"--- [{it['index']}]{suffix} {it['kind']} | {it['path']} :: {it['symbol_or_anchor']} ---\n原因: {it['reason']}\n{piece}"
            b_len = len(block.encode("utf-8")) + 2
            if cur_page == 1 and cur_cap < b_len:
                cur_page = 2
                pages_blocks.append([])
                cur_used = 0
                cur_cap = per_page_body_cap
            elif cur_used > 0 and cur_used + b_len > cur_cap:
                cur_page += 1
                pages_blocks.append([])
                cur_used = 0
                cur_cap = per_page_body_cap
            pages_blocks[cur_page - 1].append(block)
            cur_used += b_len
            if cur_page not in item_pages:
                item_pages.append(cur_page)
        it["pages"] = item_pages or [1]
        it["page"] = it["pages"][0]

    total_pages = max(1, len(pages_blocks))
    final_header = header_builder(must_read_items, total_pages=total_pages)

    rendered_pages: list[str] = []
    for p_no in range(1, total_pages + 1):
        blocks = pages_blocks[p_no - 1]
        if p_no == 1:
            parts = [final_header]
            if blocks:
                parts.append("\n================ 必读正文详情 (第 1 页) ================\n" + "\n\n".join(blocks))
            rendered_pages.append("\n".join(parts))
        else:
            p_head = f"=== skillctl context 正文续页 (第 {p_no}/{total_pages} 页 | budget={eff_budget}B) ==="
            rendered_pages.append(p_head + "\n\n" + "\n\n".join(blocks))

    return rendered_pages, must_read_items


def build_context_closure(
    query_text: str,
    page: int = 1,
    budget_bytes: int = DEFAULT_CONTEXT_BUDGET,
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    """构建 Recall 优先的 12KB 分页必读闭包（首屏 100% 必读目录 + 动态边 + 实消费交接契约 + 显式告警）。"""
    ws = workspace.resolve()
    gov = gov_dir.resolve()
    gl = global_root.resolve()

    tree_data = load_code_tree(workspace=ws, gov_dir=gov, global_root=gl)
    sg = SkillGraph(workspace=ws, gov_dir=gov, global_root=gl)
    headers = load_compiled_headers(workspace=ws, gov_dir=gov, global_root=gl).get("headers") or {}
    sidx = _load_skill_index_module(workspace=ws, global_root=gl)

    match = _match_domains_and_nodes(tree_data, query_text)
    if match["status"] == "ambiguous":
        alerts = check_runtime_health(tree_data, workspace=ws, global_root=gl)
        lines = [
            f"=== skillctl context: {query_text} [AMBIGUOUS: 命中多个业务域，已拦截防串台] ===",
            "未指定业务域前缀，该动作同时匹配多个独立域，请任选以下精确指令重查：",
        ]
        for amb in match["ambiguities"]:
            lines.append(f"  - [{amb['domain']}] {amb['top_node']} ({amb['title']})")
            lines.append(f"      $ {amb['suggested_cmd']}")
        return {
            "query": query_text,
            "status": "ambiguous",
            "locked_domains": [],
            "matched_nodes": [],
            "ambiguities": match["ambiguities"],
            "warnings": alerts,
            "must_read": [],
            "dynamic_edges": [],
            "interface_headers": [],
            "page": 1,
            "total_pages": 1,
            "budget_bytes": budget_bytes,
            "rendered_text": "\n".join(lines),
            "next_page_cmd": "",
        }

    if match["status"] != "ok" or not match["matched_nodes"]:
        alerts = check_runtime_health(tree_data, workspace=ws, global_root=gl)
        lines = [
            f"=== skillctl context: {query_text} [NOT_FOUND] ===",
            "未命中任何代码树节点。建议先运行 `python -B tools/skillctl.py tree manju` 查看全树。",
        ]
        return {
            "query": query_text,
            "status": "not_found",
            "locked_domains": [],
            "matched_nodes": [],
            "ambiguities": [],
            "warnings": alerts,
            "must_read": [],
            "dynamic_edges": [],
            "interface_headers": [],
            "page": 1,
            "total_pages": 1,
            "budget_bytes": budget_bytes,
            "rendered_text": "\n".join(lines),
            "next_page_cmd": "",
        }

    all_nodes: dict[str, dict[str, Any]] = tree_data.get("nodes") or {}
    file_ast: dict[str, dict[str, Any]] = tree_data.get("file_ast") or {}
    selected_nodes = [all_nodes[nid] for nid in match["matched_nodes"] if nid in all_nodes]

    # 收集焦点文件路径供精准健康/陈旧告警检查（含关联 Skill 的 SKILL.md）
    focus_files: set[str] = set()
    for nd in selected_nodes:
        focus_files.add(nd["id"])
        focus_files.update(nd.get("entries") or [])
        focus_files.update(nd.get("tests") or [])
        for de in nd.get("dynamic_edges") or []:
            focus_files.add(de.get("src", ""))
            focus_files.add(de.get("dst", ""))
        skill_ids_to_check = set(nd.get("skills") or [])
        for anc in nd.get("doc_anchors") or []:
            sk_n, _, _ = str(anc).partition("#")
            if sk_n:
                skill_ids_to_check.add(sk_n)
        for sid in skill_ids_to_check:
            sk_meta = sg.skills.get(sid)
            if sk_meta:
                sk_md = resolve_ref_path(sk_meta.get("path", ""), ws, gl) / "SKILL.md"
                focus_files.add(_canonical_ref(str(sk_md), ws, gl))
    alerts = check_runtime_health(tree_data, workspace=ws, global_root=gl, focus_files=focus_files)

    # 组装 Must-Read 项（去重保序）
    must_read: list[dict[str, Any]] = []
    seen_mr: set[tuple[str, str]] = set()
    collected_dyn_edges: list[dict[str, Any]] = []
    seen_dyn: set[tuple[str, str, str]] = set()
    interface_headers: list[dict[str, Any]] = []
    seen_iface: set[str] = set()

    def _add_mr(kind: str, path: str, sym_or_anc: str, reason: str, content: str) -> None:
        key = (path, sym_or_anc)
        if key in seen_mr:
            return
        seen_mr.add(key)
        must_read.append({
            "index": len(must_read) + 1,
            "kind": kind,
            "path": path,
            "symbol_or_anchor": sym_or_anc,
            "reason": reason,
            "content": content,
            "bytes": len(content.encode("utf-8")),
            "page": 1,
            "pages": [1],
        })

    # 1. 命中的 ADR 决策锁（最高优先级，绝不遗漏）
    for nd in selected_nodes:
        for adr in nd.get("hit_adrs") or []:
            conds = "\n".join(f"  - 推翻条件: {c}" for c in (adr.get("do_not_change_unless") or []))
            body = f"标题: {adr.get('title', '')}\n锁规摘要: {adr.get('rule_summary', '')}\n{conds}".strip()
            _add_mr(
                "adr_lock",
                adr.get("file", adr["id"]),
                adr["id"],
                f"L1 已批准 ADR 决策锁（保护节点 {nd['id']}）",
                body,
            )

    # 2. 文档语义锚点或主 Skill 核心块
    for nd in selected_nodes:
        anchors = nd.get("doc_anchors") or []
        if anchors:
            for anc in anchors:
                doc_p, excerpt, found = _read_skill_anchor_excerpt(anc, ws, gl, sidx, sg)
                _add_mr(
                    "skill_anchor",
                    doc_p,
                    anc,
                    f"节点 {nd['id']} 指定语义锚点" + ("" if found else " [锚点缺失告警]"),
                    excerpt,
                )
        else:
            for sid in nd.get("skills") or []:
                doc_p, excerpt, _ = _read_skill_anchor_excerpt(sid, ws, gl, sidx, sg)
                _add_mr(
                    "skill_doc",
                    doc_p,
                    f"{sid}#core",
                    f"节点 {nd['id']} 绑定主 Skill 核心规范",
                    excerpt,
                )

    # 3. 节点真实代码/规则入口（含 AST 符号与行号）
    seen_skill_doc_paths = {it["path"] for it in must_read if it["kind"] in ("skill_doc", "skill_anchor")}
    for nd in selected_nodes:
        for ref in nd.get("entries") or []:
            if not ref.endswith(".py") and ref in seen_skill_doc_paths:
                continue
            abs_p = resolve_ref_path(ref, ws, gl)
            excerpt = _format_code_file_excerpt(ref, abs_p, file_ast.get(ref))
            syms = [s["name"] for s in (file_ast.get(ref, {}).get("symbols") or [])[:5]]
            sym_label = ",".join(syms) if syms else Path(ref).name
            _add_mr(
                "code_entry" if ref.endswith(".py") else "rule_or_doc",
                ref,
                sym_label,
                f"节点 {nd['id']} 物理入口 [{nd.get('status')}]",
                excerpt,
            )

    # 4. hard_dep 强依赖 Skill 规范
    selected_skills = {sid for nd in selected_nodes for sid in (nd.get("skills") or [])}
    for nd in selected_nodes:
        for hdep in nd.get("hard_dep_skills") or []:
            if hdep in selected_skills:
                continue
            doc_p, excerpt, _ = _read_skill_anchor_excerpt(hdep, ws, gl, sidx, sg)
            _add_mr(
                "hard_dep_skill",
                doc_p,
                f"{hdep}#core",
                f"强关联 hard_dep（节点 {nd['id']} 改动必须同步对齐）",
                excerpt,
            )

    # 5. 实际消费的 flow_next 交接契约（含节点显式 consumed_handoffs，如 S5 收据 / script_delivery）
    for nd in selected_nodes:
        for hc in nd.get("consumed_handoffs") or []:
            c_file, excerpt = _load_contract_handoff_excerpt(hc, ws, gl)
            _add_mr(
                "handoff_contract",
                c_file,
                hc,
                f"节点 {nd['id']} 实际消费/签发的业务交接契约",
                excerpt,
            )

    # 6. 关联单测路径
    for nd in selected_nodes:
        for tf in nd.get("tests") or []:
            abs_t = resolve_ref_path(tf, ws, gl)
            exists_note = "已就绪" if abs_t.is_file() else "缺失"
            test_body = f"回归单测文件: {tf} ({exists_note})\n运行命令: python -B -m unittest {tf}"
            _add_mr(
                "test_suite",
                tf,
                Path(tf).stem,
                f"节点 {nd['id']} 必跑回归测试",
                test_body,
            )

    # 收集显式动态边 & 接口摘要邻居（soft_ref / 非当前消费的 flow_next）
    for nd in selected_nodes:
        for de in nd.get("dynamic_edges") or []:
            dkey = (de["src"], de["dst"], de["kind"])
            if dkey not in seen_dyn:
                seen_dyn.add(dkey)
                collected_dyn_edges.append(de)
        for sref in nd.get("soft_ref_skills") or []:
            if sref not in seen_iface and sref not in selected_skills:
                seen_iface.add(sref)
                h = headers.get(sref) or {}
                interface_headers.append({
                    "skill": sref,
                    "relation": "soft_ref (仅接口摘要)",
                    "summary": h.get("summary", ""),
                    "cli_entry": h.get("cli_entry", ""),
                })
        for fn in nd.get("flow_next") or []:
            tgt = fn.get("target", "")
            if tgt and tgt not in seen_iface and tgt not in selected_skills:
                seen_iface.add(tgt)
                h = headers.get(tgt) or {}
                interface_headers.append({
                    "skill": tgt,
                    "relation": "flow_next (下游阶段签名)",
                    "handoff_contract": fn.get("handoff_contract", ""),
                    "artifacts": fn.get("artifacts", []),
                    "summary": h.get("summary", ""),
                })

    def _build_page1_header(items_with_pages: list[dict[str, Any]], total_pages: int) -> str:
        node_desc = ", ".join(f"{nd['id']}[{nd['status']}]" for nd in selected_nodes)
        lines = [
            f"=== skillctl context: {query_text} (第 1/{total_pages} 页 | budget={budget_bytes}B) ===",
            f"锁定域: {', '.join(match['locked_domains'])} ({match['match_mode']}) | 命中节点: {node_desc}",
        ]
        if alerts:
            lines.append("\n[!] 运行态与索引告警（绝不静默忽略）:")
            for a in alerts:
                lines.append(f"  - [{a.get('code')}] {a.get('message')}")

        lines.append(f"\n[100% 完整必读清单 Must-Read ({len(items_with_pages)} 项 | 零截断)]")
        for it in items_with_pages:
            p_str = (
                f"P{it['pages'][0]}"
                if len(it["pages"]) == 1
                else f"P{it['pages'][0]}-P{it['pages'][-1]}"
            )
            lines.append(
                f"  {it['index']:02d}. [{p_str}] ({it['kind']}) {it['path']} :: {it['symbol_or_anchor']}  — {it['reason']}"
            )

        if collected_dyn_edges:
            lines.append(f"\n[显式非 AST 动态边 ({len(collected_dyn_edges)} 条)]")
            for de in collected_dyn_edges:
                st = "OK" if de.get("resolved") else "UNRESOLVED!"
                lines.append(f"  - [{de['kind']}][{st}] {de['src']} -> {de['dst']} ({de.get('note', '')})")

        if interface_headers:
            lines.append(f"\n[外部弱关联/下游接口头摘要 ({len(interface_headers)} 项，无需通读)]")
            for ih in interface_headers:
                extra = f" | 产物={ih['artifacts']}" if ih.get("artifacts") else ""
                lines.append(f"  - {ih['skill']} [{ih['relation']}]: {ih['summary']}{extra}")

        return "\n".join(lines)

    pages_text, must_read_paged = _paginate_closure(_build_page1_header, must_read, budget_bytes)
    total_pages = len(pages_text)
    raw_page = int(page)
    page_out_of_range = raw_page < 1 or raw_page > total_pages
    if page_out_of_range:
        alerts = list(alerts) + [{
            "code": "PAGE_OUT_OF_RANGE",
            "message": f"请求页码 --page {raw_page} 超出有效范围 [1, {total_pages}]，已回落至边界页。",
            "requested_page": raw_page,
            "total_pages": total_pages,
        }]
    req_page = max(1, min(raw_page, total_pages))
    rendered = pages_text[req_page - 1]
    if page_out_of_range:
        rendered = f"[!] PAGE_OUT_OF_RANGE: 请求页码 {raw_page} 超出总页数 {total_pages}，当前展示第 {req_page}/{total_pages} 页。\n\n" + rendered
    next_cmd = (
        f'python -B tools/skillctl.py context "{query_text}" --page {req_page + 1} --budget {budget_bytes}'
        if req_page < total_pages
        else ""
    )
    if next_cmd:
        rendered += f"\n\n[翻页继续读取] $ {next_cmd}"

    # JSON 输出中剔除冗余大正文或保留完整元数据
    mr_meta = [
        {k: v for k, v in it.items() if k != "content"}
        for it in must_read_paged
    ]
    return {
        "query": query_text,
        "status": "ok",
        "locked_domains": match["locked_domains"],
        "match_mode": match["match_mode"],
        "matched_nodes": [nd["id"] for nd in selected_nodes],
        "warnings": alerts,
        "must_read": mr_meta,
        "dynamic_edges": collected_dyn_edges,
        "interface_headers": interface_headers,
        "page": req_page,
        "total_pages": total_pages,
        "budget_bytes": budget_bytes,
        "rendered_text": rendered,
        "next_page_cmd": next_cmd,
    }


# ==============================================================================
# 作用域参数与 file:symbol 影响分析（skillctl impact 升级）
# ==============================================================================

def _is_file_symbol_target(target: str) -> tuple[str, str] | None:
    """区分 file:symbol 与 Windows 盘符路径（<WORKSPACE_ROOT>/... / global:...）。"""
    t = (target or "").strip()
    if ":" not in t:
        return None
    if t.startswith("global:"):
        rest = t[len("global:"):]
        if ":" not in rest:
            return None
        fp, sym = rest.rsplit(":", 1)
        return f"global:{fp}", sym
    if re.match(r"^[A-Za-z]:[/\\]", t):
        # 绝对路径后再跟 :symbol
        tail = t[2:]
        if ":" not in tail:
            return None
        fp, sym = t.rsplit(":", 1)
        return fp, sym
    fp, sym = t.rsplit(":", 1)
    if fp.endswith((".py", ".md", ".yaml", ".yml", ".ps1", ".bat")) and sym:
        return fp, sym
    return None


def analyze_scoped_impact(
    target: str,
    change_type: str = "auto",
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
    *,
    record_receipt: bool = False,
) -> dict[str, Any]:
    """统一影响分析：支持 scoped_param（如 libtv.settings.ratio）、file:symbol 与既有 SkillGraph.impact。"""
    ws = workspace.resolve()
    gov = gov_dir.resolve()
    gl = global_root.resolve()

    tree_data = load_code_tree(workspace=ws, gov_dir=gov, global_root=gl)
    sg = SkillGraph(workspace=ws, gov_dir=gov, global_root=gl)
    scoped_params: dict[str, Any] = tree_data.get("scoped_params") or {}
    all_nodes: dict[str, dict[str, Any]] = tree_data.get("nodes") or {}
    static_edges: list[dict[str, Any]] = tree_data.get("static_import_edges") or []
    dyn_edges: list[dict[str, Any]] = tree_data.get("dynamic_edges") or []

    t = (target or "").strip()

    # Case 1: 命中 scoped_param（如 libtv.settings.ratio / project.aspect_ratio）
    if t in scoped_params:
        pspec = scoped_params[t]
        owner_nodes = [all_nodes[nid] for nid in (pspec.get("owner_nodes") or []) if nid in all_nodes]
        tracked_files = {x["file"] for x in (pspec.get("tracked_symbols") or [])}
        focus_set: set[str] = set(tracked_files)
        for nd in owner_nodes:
            focus_set.add(nd["id"])
            tracked_files.update(nd.get("entries") or [])
            focus_set.update(nd.get("entries") or [])
            focus_set.update(nd.get("tests") or [])
            for sid in nd.get("skills") or []:
                sk_meta = sg.skills.get(sid)
                if sk_meta:
                    sk_md = resolve_ref_path(sk_meta.get("path", ""), ws, gl) / "SKILL.md"
                    focus_set.add(_canonical_ref(str(sk_md), ws, gl))
        for test_p in pspec.get("tests") or []:
            focus_set.add(_canonical_ref(str(test_p), ws, gl))

        hit_static = [e for e in static_edges if e["src"] in tracked_files or e["dst"] in tracked_files]
        hit_dyn = [
            e for e in dyn_edges
            if e["node_id"] in (pspec.get("owner_nodes") or [])
            or e["src"] in tracked_files
            or e["dst"] in tracked_files
            or any(d in tracked_files for d in (e.get("resolved_dst") or []))
        ]
        unresolved_dyn = [e for e in hit_dyn if not e.get("resolved")]

        hit_adrs: dict[str, dict[str, Any]] = {}
        for nd in owner_nodes:
            for a in nd.get("hit_adrs") or []:
                hit_adrs[a["id"]] = a
        for tf in tracked_files:
            for a in sg.adrs_locking_file(tf):
                hit_adrs[a["id"]] = {
                    "id": a["id"],
                    "title": a.get("title", ""),
                    "rule_summary": a.get("rule_summary", ""),
                    "do_not_change_unless": a.get("do_not_change_unless", []),
                    "file": a.get("_file", ""),
                }

        req_tests = ["python -B tools/skillctl.py check"]
        for test_p in pspec.get("tests") or []:
            req_tests.append(_format_unittest_cmd(str(test_p), ws, gl))

        alerts = check_runtime_health(tree_data, workspace=ws, global_root=gl, focus_files=focus_set)
        res = {
            "target": t,
            "kind": "scoped_param",
            "identifier": t,
            "title": pspec.get("title", ""),
            "domain": pspec.get("domain", ""),
            "change_type": change_type,
            "owner_nodes": [nd["id"] for nd in owner_nodes],
            "tracked_symbols": pspec.get("tracked_symbols") or [],
            "doc_anchors": pspec.get("doc_anchors") or [],
            "notes": pspec.get("notes") or [],
            "static_edges": hit_static,
            "dynamic_edges": hit_dyn,
            "unresolved_dynamic_edges": unresolved_dyn,
            "hit_adrs": list(hit_adrs.values()),
            "warnings": alerts,
            "required_tests": req_tests,
        }
        if record_receipt:
            sg._record_impact_receipt(t, {"kind": "scoped_param", "hit_adrs": res["hit_adrs"]})
        return res

    # Case 2: 命中 file:symbol（支持顶层符号与 Class.method；按导入/关联图过滤避免 :main 全仓误报）
    fs_pair = _is_file_symbol_target(t)
    if fs_pair is not None:
        raw_file, sym_name = fs_pair
        canon_file = _canonical_ref(raw_file, ws, gl)
        abs_file = resolve_ref_path(raw_file, ws, gl)
        target_stem = abs_file.stem
        class_part, _, method_part = sym_name.partition(".")

        hit_static = [e for e in static_edges if e["src"] == canon_file or e["dst"] == canon_file]
        hit_dyn = [
            e for e in dyn_edges
            if e["src"] == canon_file
            or e["dst"] == canon_file
            or canon_file in (e.get("resolved_dst") or [])
            or canon_file in (e.get("resolved_src") or [])
        ]
        connected_files: set[str] = {canon_file}
        for e in hit_static:
            connected_files.add(e["src"])
            connected_files.add(e["dst"])
        for e in hit_dyn:
            connected_files.add(e["src"])
            connected_files.add(e["dst"])
            connected_files.update(e.get("resolved_src") or [])
            connected_files.update(e.get("resolved_dst") or [])

        ast_refs: list[dict[str, Any]] = []
        file_ast_map: dict[str, dict[str, Any]] = tree_data.get("file_ast") or {}
        for f_ref in sorted(file_ast_map.keys()):
            if f_ref not in connected_files:
                imports = file_ast_map[f_ref].get("imports") or []
                if not any(target_stem == imp.split(".")[-1] or target_stem in imp.split(".") for imp in imports):
                    continue
            p = resolve_ref_path(f_ref, ws, gl)
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if method_part:
                if class_part not in text and method_part not in text:
                    continue
                if f_ref == canon_file:
                    pat = rf"(?:def\s+{re.escape(method_part)}\b|\.{re.escape(method_part)}\b|\b{re.escape(class_part)}\b)"
                else:
                    pat = rf"(?:\.{re.escape(method_part)}\b|\b{re.escape(sym_name)}\b)"
            else:
                if sym_name not in text:
                    continue
                pat = rf"\b{re.escape(sym_name)}\b"
            matched_lines = [
                i + 1 for i, ln in enumerate(text.splitlines())
                if re.search(pat, ln)
            ]
            if matched_lines:
                ast_refs.append({"file": f_ref, "lines": matched_lines[:15], "count": len(matched_lines)})

        owner_nodes = [nid for nid, nd in all_nodes.items() if canon_file in (nd.get("entries") or [])]
        hit_adrs = [
            {
                "id": a["id"],
                "title": a.get("title", ""),
                "rule_summary": a.get("rule_summary", ""),
                "do_not_change_unless": a.get("do_not_change_unless", []),
                "file": a.get("_file", ""),
            }
            for a in sg.adrs_locking_file(abs_file)
        ]
        req_tests = ["python -B tools/skillctl.py check"]
        focus_set = {canon_file, *owner_nodes}
        for nid in owner_nodes:
            for tf in all_nodes[nid].get("tests") or []:
                focus_set.add(tf)
                cmd = _format_unittest_cmd(tf, ws, gl)
                if cmd not in req_tests:
                    req_tests.append(cmd)
            for sid in all_nodes[nid].get("skills") or []:
                sk_meta = sg.skills.get(sid)
                if sk_meta:
                    sk_md = resolve_ref_path(sk_meta.get("path", ""), ws, gl) / "SKILL.md"
                    focus_set.add(_canonical_ref(str(sk_md), ws, gl))
        alerts = check_runtime_health(tree_data, workspace=ws, global_root=gl, focus_files=focus_set)
        res = {
            "target": t,
            "kind": "file_symbol",
            "identifier": f"{canon_file}:{sym_name}",
            "file": canon_file,
            "symbol": sym_name,
            "file_exists": abs_file.is_file(),
            "change_type": change_type,
            "owner_nodes": owner_nodes,
            "symbol_references": ast_refs,
            "static_edges": hit_static,
            "dynamic_edges": hit_dyn,
            "unresolved_dynamic_edges": [e for e in hit_dyn if not e.get("resolved")],
            "hit_adrs": hit_adrs,
            "warnings": alerts,
            "required_tests": req_tests,
        }
        if record_receipt:
            sg._record_impact_receipt(canon_file, {"kind": "file_symbol", "hit_adrs": hit_adrs})
        return res

    # Case 3: 经典 SkillGraph.impact + 附带代码树静态/动态边信息
    base = sg.impact(t, change_type=change_type, record_receipt=record_receipt)
    canon_t = _canonical_ref(t, ws, gl)
    match_refs: set[str] = {canon_t}
    for rid in base.get("related_rules") or []:
        r_meta = sg.rules.get(rid)
        if r_meta and r_meta.get("path"):
            match_refs.add(_canonical_ref(str(r_meta["path"]), ws, gl))
    seed_set = set(base.get("seed_skills") or [])
    seed_node_ids = {
        nid for nid, nd in all_nodes.items()
        if any(sid in seed_set for sid in (nd.get("skills") or []))
    }
    base["static_edges"] = [
        e for e in static_edges
        if e["src"] in match_refs or e["dst"] in match_refs
    ]
    base["dynamic_edges"] = [
        e for e in dyn_edges
        if e["src"] in match_refs
        or e["dst"] in match_refs
        or any(d in match_refs for d in (e.get("resolved_dst") or []))
        or any(s in match_refs for s in (e.get("resolved_src") or []))
        or (base.get("kind") in ("skill", "rule") and e.get("node_id") in seed_node_ids)
    ]
    focus_c3 = {canon_t}
    for sid in base.get("seed_skills") or []:
        sk_meta = sg.skills.get(sid)
        if sk_meta:
            sk_md = resolve_ref_path(sk_meta.get("path", ""), ws, gl) / "SKILL.md"
            focus_c3.add(_canonical_ref(str(sk_md), ws, gl))
    base["warnings"] = check_runtime_health(tree_data, workspace=ws, global_root=gl, focus_files=focus_c3)
    return base


def format_scoped_impact_text(res: dict[str, Any]) -> str:
    """格式化 scoped_param / file_symbol 影响分析文本输出。"""
    kind = res.get("kind")
    lines = [f"=== skillctl impact: {res['target']} ({kind}:{res['identifier']}) ==="]
    if res.get("title"):
        lines.append(f"说明: {res['title']}")
    if res.get("warnings"):
        lines.append("\n[!] 运行态/索引告警:")
        for w in res["warnings"]:
            lines.append(f"  - [{w.get('code')}] {w.get('message')}")
    if res.get("hit_adrs"):
        lines.append("\n[!!] 命中 ADR 决策锁（改前必须核对证据并获用户确认）：")
        for a in res["hit_adrs"]:
            lines.append(f"  - {a['id']} ({a['file']}): {a['title']} — {a['rule_summary']}")
    lines.append(f"\n[1] 归属代码树节点 ({len(res.get('owner_nodes') or [])}): {', '.join(res.get('owner_nodes') or []) or '无'}")
    if kind == "scoped_param":
        lines.append(f"[2] 追踪代码符号 ({len(res.get('tracked_symbols') or [])}):")
        for s in res.get("tracked_symbols") or []:
            st = f"L{s['lineno']}" if s.get("symbol_found") else ("文件存在/符号未直出" if s.get("exists") else "文件缺失!")
            lines.append(f"  - {s['file']}:{s['symbol']} [{st}]")
        if res.get("doc_anchors"):
            lines.append(f"[3] 关联文档锚点: {', '.join(res['doc_anchors'])}")
        if res.get("notes"):
            lines.append("[4] 契约不变量:")
            for n in res["notes"]:
                lines.append(f"  - {n}")
    elif kind == "file_symbol":
        lines.append(f"[2] 全仓引用位置 ({len(res.get('symbol_references') or [])} 个文件):")
        for r in res.get("symbol_references") or []:
            lns = ",".join(str(x) for x in r["lines"][:8])
            lines.append(f"  - {r['file']} (共 {r['count']} 处: L{lns})")

    lines.append(f"\n[静态 AST 导入边 ({len(res.get('static_edges') or [])} 条)]:")
    for e in (res.get("static_edges") or [])[:15]:
        lines.append(f"  - {e['src']} -> {e['dst']}")
    lines.append(f"[显式动态边 ({len(res.get('dynamic_edges') or [])} 条)]:")
    for e in res.get("dynamic_edges") or []:
        st = "OK" if e.get("resolved") else "UNRESOLVED!"
        lines.append(f"  - [{e['kind']}][{st}] {e['src']} -> {e['dst']} ({e.get('note', '')})")
    if res.get("unresolved_dynamic_edges"):
        lines.append(f"[!] 存在 {len(res['unresolved_dynamic_edges'])} 条未解析动态边，请人工复核！")
    lines.append("\n[必跑回归命令]:")
    for cmd in res.get("required_tests") or []:
        lines.append(f"  $ {cmd}")
    return "\n".join(lines)
