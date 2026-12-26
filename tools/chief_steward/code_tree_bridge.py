"""Bidirectional bridge between Chief Steward and the workspace Manju Code Tree (tools/skillgov)."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

from .paths import StewardPaths, resolve_paths


def _ensure_tools_on_path(paths: StewardPaths) -> None:
    tools_dir = str(paths.workspace / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)


def _git_dirty_code_files(paths: StewardPaths) -> list[str]:
    if not (paths.workspace / ".git").exists():
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(paths.workspace), "status", "--porcelain", "--", "tools", "governance", ".agents"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def inspect_code_tree(
    paths: StewardPaths | None = None,
    *,
    node_ids: list[str] | None = None,
    run_lint: bool = False,
    include_sop_lint: bool = False,
    include_git: bool = False,
) -> dict[str, Any]:
    """Inspect Manju code tree runtime health, node status, ADR/test links, and optional C14-C22 governance lint."""
    p = paths or resolve_paths()
    _ensure_tools_on_path(p)
    try:
        from skillgov.code_tree import check_runtime_health, load_code_tree
        from skillgov.linter import run_governance_lint
    except Exception as exc:
        return {
            "ok": False,
            "available": False,
            "error": f"Failed to import skillgov: {exc}",
            "alerts": [{"code": "SKILLGOV_IMPORT_ERROR", "message": str(exc)}],
            "lint_errors": [],
            "lint_warnings": [],
        }

    try:
        tree_data = load_code_tree(workspace=p.workspace, gov_dir=p.gov_dir, global_root=p.global_root)
    except Exception as exc:
        return {
            "ok": False,
            "available": False,
            "error": f"Failed to load code tree: {exc}",
            "alerts": [{"code": "CODE_TREE_LOAD_ERROR", "message": str(exc)}],
            "lint_errors": [],
            "lint_warnings": [],
        }

    raw_nodes = tree_data.get("nodes") or {}
    if isinstance(raw_nodes, dict):
        all_nodes: dict[str, dict[str, Any]] = {
            k: v for k, v in raw_nodes.items() if isinstance(v, dict)
        }
    else:
        all_nodes = {
            n["id"]: n for n in raw_nodes if isinstance(n, dict) and n.get("id")
        }

    target_ids = list(node_ids) if node_ids else sorted(all_nodes.keys())
    unknown_nodes: list[str] = []
    matched_nodes: list[dict[str, Any]] = []
    focus_files: set[str] | None = set() if node_ids else None
    tests: list[str] = []
    adrs: set[str] = set()
    non_active_nodes: list[dict[str, str]] = []

    for nid in target_ids:
        node = all_nodes.get(nid)
        if not node:
            unknown_nodes.append(nid)
            continue
        matched_nodes.append(node)
        status = node.get("status", "unknown")
        if status != "active":
            non_active_nodes.append({"id": nid, "status": status, "title": node.get("title", "")})
        for t in node.get("tests") or []:
            if t not in tests:
                tests.append(t)
        for adr in (node.get("hit_adrs") or node.get("policy_locks") or []):
            if isinstance(adr, dict):
                aid = adr.get("id") or adr.get("adr_id")
                if aid:
                    adrs.add(str(aid))
            elif isinstance(adr, str) and adr:
                adrs.add(adr)
        if focus_files is not None:
            for ref in (node.get("entries") or []) + (node.get("tests") or []) + (node.get("related_rules") or []):
                if isinstance(ref, str) and ref:
                    focus_files.add(ref)

    alerts = check_runtime_health(
        tree_data,
        workspace=p.workspace,
        global_root=p.global_root,
        focus_files=focus_files,
    )
    if unknown_nodes:
        alerts.insert(
            0,
            {
                "code": "UNKNOWN_CODE_TREE_NODES",
                "message": f"项目绑定了代码树中不存在的节点: {', '.join(unknown_nodes)}",
                "nodes": unknown_nodes,
            },
        )

    lint_errors: list[dict[str, Any]] = []
    lint_warnings: list[dict[str, Any]] = []
    lint_ran = False
    if run_lint:
        lint_ran = True
        lint_res = run_governance_lint(
            workspace=p.workspace,
            gov_dir=p.gov_dir,
            global_root=p.global_root,
            include_sop_lint=include_sop_lint,
        )
        for f in lint_res.get("findings") or []:
            if f.get("severity") == "ERROR":
                lint_errors.append(f)
            elif f.get("severity") == "WARN":
                lint_warnings.append(f)

    dirty_files = _git_dirty_code_files(p) if include_git else []
    status_counts = {
        "total": len(all_nodes),
        "active": sum(1 for n in all_nodes.values() if n.get("status") == "active"),
        "legacy_mapped": sum(1 for n in all_nodes.values() if n.get("status") == "legacy_mapped"),
        "placeholder": sum(1 for n in all_nodes.values() if n.get("status") == "placeholder"),
    }

    ok = not alerts and not lint_errors
    return {
        "ok": ok,
        "available": True,
        "tree_version": tree_data.get("version", ""),
        "compiled_at": tree_data.get("generated_at", tree_data.get("compiled_at", "")),
        "status_counts": status_counts,
        "scoped_node_count": len(matched_nodes),
        "scoped_nodes": [n["id"] for n in matched_nodes],
        "unknown_nodes": unknown_nodes,
        "non_active_nodes": non_active_nodes,
        "alerts": alerts,
        "lint_ran": lint_ran,
        "lint_errors": lint_errors,
        "lint_warnings": lint_warnings,
        "tests": tests,
        "adrs": sorted(adrs),
        "dirty_code_files_count": len(dirty_files),
        "dirty_code_files_sample": dirty_files[:12],
    }


def format_dashboard_section(report: dict[str, Any]) -> list[str]:
    """Render concise code-tree health section for dashboard.md."""
    lines = ["## 五、当前代码树实时体检（联动 `governance/manju_tree.yaml`）", ""]
    if not report.get("available"):
        lines.append(f"- ⚠️ **代码树未连通**：{report.get('error', 'unknown error')}")
        return lines

    sc = report.get("status_counts") or {}
    badge = "✅ 健康（0 告警）" if report.get("ok") else f"⚠️ 发现问题（告警 {len(report.get('alerts') or [])} / Lint错误 {len(report.get('lint_errors') or [])}）"
    lines.append(
        f"- **健康判定**：{badge}｜节点 `{sc.get('active', 0)}/{sc.get('total', 0)}` active"
        f"（legacy={sc.get('legacy_mapped', 0)}, placeholder={sc.get('placeholder', 0)}）"
    )
    if report.get("alerts"):
        lines.append("- **实时告警**：")
        for a in report["alerts"]:
            lines.append(f"  - `[{a.get('code')}]` {a.get('message')}")
    if report.get("lint_errors"):
        lines.append("- **治理门禁 ERROR（C14-C22）**：")
        for e in report["lint_errors"][:8]:
            lines.append(f"  - `[{e.get('code')}]` `{e.get('location')}` :: {e.get('message')}")
    if not report.get("ok"):
        lines.append("- **一键核查命令**：`python -B tools/chief_steward/steward_cli.py tree-health --lint` / `python -B tools/skillctl.py compile && python -B tools/skillctl.py check`")
    return lines


def format_dispatch_context(report: dict[str, Any], project_id: str) -> str:
    """Compact code-tree context injected into dispatched worker window prompts."""
    if not report.get("available") or not report.get("scoped_nodes"):
        return ""
    nodes_str = ", ".join(report["scoped_nodes"][:8])
    badge = "健康(0告警)" if report.get("ok") else f"存在{len(report.get('alerts') or [])}项代码树告警"
    parts = [
        f"【代码树联动快照（项目 `{project_id}` · {badge}）】",
        f"- 关联节点：{nodes_str}",
    ]
    if report.get("adrs"):
        parts.append(f"- 涉及 ADR 锁：{', '.join(report['adrs'])}（修改锁定文件前必先 `python -B tools/skillctl.py impact <目标>`）")
    if report.get("alerts"):
        for a in report["alerts"][:4]:
            parts.append(f"- ⚠️ 告警 `[{a.get('code')}]`：{a.get('message')}")
    if report.get("tests"):
        parts.append(f"- 关联单测：{', '.join(report['tests'][:4])}")
    return "\n".join(parts)
