"""脚手架（new-skill / new-adr）、盘点报告生成与 Git diff ADR 锁核查。"""
from __future__ import annotations

import datetime as dt
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

from .graph import SkillGraph
from .loader import (
    GLOBAL_CONFIG_ROOT,
    GOV_DIR,
    WORKSPACE_ROOT,
    discover_disk_skills,
    load_adrs,
    load_registry,
    load_yaml_file,
)


def build_inventory(
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    reg = load_registry(gov_dir)
    reg_map = {s["id"]: s for s in (reg.get("skills") or []) if isinstance(s, dict) and s.get("id")}
    disk_skills = discover_disk_skills(workspace / ".agents" / "skills", global_root / "skills")
    disk_map = {d["id"]: d for d in disk_skills}

    rows: list[dict[str, Any]] = []
    for d in disk_skills:
        sid = d["id"]
        rm = reg_map.get(sid) or {}
        rels = rm.get("relations") or {}
        rows.append({
            "id": sid,
            "scope": d["scope"],
            "entry": d["entry"],
            "md_count": d["md_count"],
            "registered": sid in reg_map,
            "domain": rm.get("domain", "UNREGISTERED"),
            "layer": rm.get("layer", "?"),
            "status": rm.get("status", "unregistered"),
            "hard_dep": len(rels.get("hard_dep") or []),
            "soft_ref": len(rels.get("soft_ref") or []),
            "flow_next": len(rels.get("flow_next") or []),
            "policy_lock": rels.get("policy_lock") or [],
            "last_verified": rm.get("last_verified", ""),
        })

    rules_dir = workspace / ".agents" / "rules"
    rules_count = len(list(rules_dir.glob("*.md"))) if rules_dir.is_dir() else 0
    total_md = sum(r["md_count"] for r in rows) + rules_count
    return {
        "generated_at": dt.date.today().isoformat(),
        "active_skill_packages": len(rows),
        "workspace_skills": sum(1 for r in rows if r["scope"] == "workspace"),
        "global_skills": sum(1 for r in rows if r["scope"] == "global"),
        "rules_count": rules_count,
        "total_active_markdown_docs": total_md,
        "unregistered": sorted(set(disk_map) - set(reg_map)),
        "ghost_registered": sorted(sid for sid in set(reg_map) - set(disk_map) if reg_map[sid].get("status") != "archived"),
        "deprecated": sorted(r["id"] for r in rows if r["status"] == "deprecated"),
        "skills": rows,
    }


def format_inventory_markdown(inv: dict[str, Any]) -> str:
    lines = [
        f"# Skill-as-Code 全盘资产盘点报告（{inv['generated_at']}）",
        "",
        f"- 活跃 Skill 包：**{inv['active_skill_packages']}**（工作区 {inv['workspace_skills']} + 全局 {inv['global_skills']}）",
        f"- 条件规则（`.agents/rules`）：**{inv['rules_count']}** 份",
        f"- 活跃规范 Markdown 文档总计：**{inv['total_active_markdown_docs']}** 份",
        f"- 未登记项：{inv['unregistered'] or '无'} | 幽灵登记：{inv['ghost_registered'] or '无'} | 待退役/已弃用：{inv['deprecated'] or '无'}",
        "",
        "| Skill ID | Scope | Domain | Layer | Status | MD数 | hard_dep | soft_ref | flow_next | ADR锁 |",
        "|---|---|---|---|---|---:|---:|---:|---:|---|",
    ]
    for r in inv["skills"]:
        adrs = ",".join(r["policy_lock"]) or "-"
        lines.append(
            f"| `{r['id']}` | {r['scope']} | {r['domain']} | {r['layer']} | {r['status']} | "
            f"{r['md_count']} | {r['hard_dep']} | {r['soft_ref']} | {r['flow_next']} | {adrs} |"
        )
    return "\n".join(lines) + "\n"


def _git_has_head(repo: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode == 0


def _parse_name_status_lines(stdout: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for raw_ln in stdout.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        parts = ln.split("\t")
        code = parts[0]
        if code.startswith(("R", "C")) and len(parts) >= 3:
            entries.append({"status": code, "old_path": parts[1].replace("\\", "/"), "new_path": parts[2].replace("\\", "/")})
        elif len(parts) >= 2:
            p = parts[1].replace("\\", "/")
            entries.append({"status": code, "old_path": p, "new_path": p})
    return entries


def _run_repo_name_status(repo: Path, staged: bool) -> tuple[str, list[dict[str, Any]], str]:
    """执行 git diff --name-status -M，返回 (status, entries, error_msg)。
    - staged=True: 仅检查 index（--cached）；
    - staged=False: 对比 HEAD（同时捕获已暂存 git add/mv/rm 与未暂存变更）并并入未追踪文件，防止暂存绕过。
    对重命名(R)/复制(C)同时返回 old_path 与 new_path，绝不静默忽略非零退出码。
    """
    if not repo.is_dir():
        return "missing", [], ""
    if not (repo / ".git").exists():
        return "not_a_git_repo", [], ""

    entries: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    def _extend(items: list[dict[str, Any]]) -> None:
        for it in items:
            k = (it["status"], it["old_path"], it["new_path"])
            if k not in seen_keys:
                seen_keys.add(k)
                entries.append(it)

    if staged:
        cmd = ["git", "-C", str(repo), "-c", "core.quotepath=false", "diff", "--name-status", "-M", "--cached"]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"git rc={proc.returncode}").strip()
            return "error", [], f"{repo}: {err}"
        _extend(_parse_name_status_lines(proc.stdout))
        return "ok", entries, ""

    if _git_has_head(repo):
        cmd = ["git", "-C", str(repo), "-c", "core.quotepath=false", "diff", "--name-status", "-M", "HEAD"]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"git rc={proc.returncode}").strip()
            return "error", [], f"{repo}: {err}"
        _extend(_parse_name_status_lines(proc.stdout))
    else:
        for extra in (["--cached"], []):
            cmd = ["git", "-C", str(repo), "-c", "core.quotepath=false", "diff", "--name-status", "-M", *extra]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"git rc={proc.returncode}").strip()
                return "error", [], f"{repo}: {err}"
            _extend(_parse_name_status_lines(proc.stdout))

    untracked_proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if untracked_proc.returncode == 0:
        for raw_ln in untracked_proc.stdout.splitlines():
            p = raw_ln.strip().replace("\\", "/")
            if p:
                _extend([{"status": "??", "old_path": p, "new_path": p}])

    return "ok", entries, ""


def _git_show_yaml(repo: Path, spec: str) -> dict[str, Any] | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", spec],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    try:
        data = yaml.safe_load(proc.stdout)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _load_head_adrs(workspace: Path) -> dict[str, dict[str, Any]]:
    """从 HEAD 读取所有历史 accepted ADR（防止通过删改/清空盘面 ADR 文件绕过锁）。"""
    out: dict[str, dict[str, Any]] = {}
    if not (workspace / ".git").exists() or not _git_has_head(workspace):
        return out
    proc = subprocess.run(
        ["git", "-C", str(workspace), "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", "HEAD", "governance/decisions"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return out
    for raw_ln in proc.stdout.splitlines():
        p = raw_ln.strip().replace("\\", "/")
        if not (p.startswith("governance/decisions/ADR-") and p.endswith(".yaml")):
            continue
        data = _git_show_yaml(workspace, f"HEAD:{p}")
        if not data or not data.get("id"):
            continue
        data["_file"] = p
        out[str(data["id"]).strip()] = data
    return out


def _read_adr_at_target(workspace: Path, rel_path: str, staged: bool) -> dict[str, Any] | None:
    if staged and (workspace / ".git").exists():
        return _git_show_yaml(workspace, f":{rel_path}")
    full = workspace / rel_path
    if not full.is_file():
        return None
    try:
        data = load_yaml_file(full)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_supersedes(data: dict[str, Any]) -> list[str]:
    sup = data.get("supersedes")
    if isinstance(sup, str) and sup.strip() and sup.strip().lower() != "null":
        return [sup.strip()]
    if isinstance(sup, list):
        return [str(x).strip() for x in sup if str(x or "").strip() and str(x).strip().lower() != "null"]
    return []


_MISSING = object()


def _dot_get(data: Any, dot_path: str) -> Any:
    cur = data
    for part in dot_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _yaml_file_keys_changed(
    head_yaml: dict[str, Any] | None,
    cur_yaml: dict[str, Any] | None,
    rel_path: str,
    adr: dict[str, Any],
) -> bool:
    """对声明了 locks.file_keys[rel_path] 的受锁 YAML 文件执行键级精确比对（未声明或解析失败一律 fail-closed 返回 True）。"""
    fkeys_map = (adr.get("locks") or {}).get("file_keys")
    if not isinstance(fkeys_map, dict):
        return True
    norm_rel = rel_path.replace("\\", "/").lstrip("./")
    keys: list[str] = []
    for k, v in fkeys_map.items():
        if str(k).replace("\\", "/").lstrip("./") == norm_rel and isinstance(v, list):
            keys = [str(x).strip() for x in v if str(x or "").strip()]
            break
    if not keys:
        return True
    if not isinstance(head_yaml, dict) or not isinstance(cur_yaml, dict):
        return True
    for key in keys:
        if _dot_get(head_yaml, key) != _dot_get(cur_yaml, key):
            return True
    return False


def _policy_keys_changed(
    head_policies: dict[str, Any] | None,
    cur_policies: dict[str, Any] | None,
    adr: dict[str, Any],
) -> bool:
    """对 governance/policies.yaml 执行键级精确锁比对（任意解析失败或未声明 policy_keys 时 fail-closed 返回 True）。"""
    if not isinstance(head_policies, dict) or not isinstance(cur_policies, dict):
        return True
    pkeys = [str(x).strip() for x in ((adr.get("locks") or {}).get("policy_keys") or []) if str(x or "").strip()]
    if not pkeys:
        return True
    checked_parents: set[str] = set()
    for key in pkeys:
        if _dot_get(head_policies, key) != _dot_get(cur_policies, key):
            return True
        if "." in key:
            parent = key.rsplit(".", 1)[0]
            if parent not in checked_parents:
                checked_parents.add(parent)
                if _dot_get(head_policies, parent) != _dot_get(cur_policies, parent):
                    return True
    return False


def _collect_approved_adr_ids(
    ws_entries: list[dict[str, Any]],
    workspace: Path,
    *,
    staged: bool = False,
    head_adrs: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, set[str], list[str], set[str]]:
    """严格审批提取：仅当 diff 中存在独立的新增/变更 ADR 文件且 status == 'accepted' 并显式 supersedes 目标 ADR ID 时，
    才视为有效审批（严禁 status: proposed 草稿或给原 ADR 加注释自审绕过）。
    同时返回本次 diff 新签发（不存在于 HEAD）的 accepted 继任 ADR ID 集合，防止新 ADR 继承 locks.files 时在创建提交中自锁。"""
    adr_files: list[str] = []
    covered: set[str] = set()
    newly_added_accepted_adrs: set[str] = set()
    head_ids = set((head_adrs or {}).keys())
    for ent in ws_entries:
        st = ent["status"]
        for p in {ent["old_path"], ent["new_path"]}:
            if p.startswith("governance/decisions/ADR-") and p.endswith(".yaml"):
                if p not in adr_files:
                    adr_files.append(p)
        # 删除原 ADR 绝不构成审批
        if st.startswith("D"):
            continue
        new_p = ent["new_path"]
        if not (new_p.startswith("governance/decisions/ADR-") and new_p.endswith(".yaml")):
            continue
        data = _read_adr_at_target(workspace, new_p, staged=staged)
        if not data:
            continue
        status_val = str(data.get("status") or "").strip().lower()
        aid = str(data.get("id") or "").strip()
        if status_val != "accepted" or not aid:
            continue
        sup_targets = [s for s in _extract_supersedes(data) if s and s != aid]
        for sup_id in sup_targets:
            covered.add(sup_id)
        if aid not in head_ids:
            newly_added_accepted_adrs.add(aid)
    return bool(adr_files), covered, adr_files, newly_added_accepted_adrs


def check_adr_git_diff(
    staged: bool = False,
    workspace: Path = WORKSPACE_ROOT,
    gov_dir: Path = GOV_DIR,
    global_root: Path = GLOBAL_CONFIG_ROOT,
) -> dict[str, Any]:
    """检查工作区与全局双仓 git diff（含重命名新旧双路径、HEAD 基线锁并集与 ADR 文件防篡改）是否触碰受 accepted ADR 锁定的文件。"""
    sg = SkillGraph(workspace=workspace, gov_dir=gov_dir, global_root=global_root)
    repo_statuses: dict[str, str] = {}
    git_errors: list[str] = []
    all_entries: list[tuple[str, dict[str, Any]]] = []

    ws_status, ws_entries, ws_err = _run_repo_name_status(workspace, staged=staged)
    repo_statuses["workspace"] = ws_status
    if ws_err:
        git_errors.append(ws_err)
    for ent in ws_entries:
        all_entries.append(("workspace", ent))

    gl_status, gl_entries, gl_err = _run_repo_name_status(global_root, staged=staged)
    repo_statuses["global"] = gl_status
    if gl_err:
        git_errors.append(gl_err)
    for ent in gl_entries:
        all_entries.append(("global", ent))

    # 合并 HEAD 与当前盘面的 accepted ADR 锁表（防止删改/清空 ADR YAML 绕过锁校验）
    head_adrs = _load_head_adrs(workspace)
    has_adr_update, approved_adr_ids, adr_files_in_diff, newly_added_accepted_adrs = _collect_approved_adr_ids(
        ws_entries, workspace, staged=staged, head_adrs=head_adrs
    )
    head_policies_cache: dict[str, Any] | None = None
    cur_policies_cache: dict[str, Any] | None = None
    policies_loaded = False
    yaml_pair_cache: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}

    head_accepted_by_file: dict[str, list[dict[str, Any]]] = {}
    for aid, hadr in head_adrs.items():
        if str(hadr.get("status") or "").strip().lower() != "accepted":
            continue
        for lf in (hadr.get("locks") or {}).get("files") or []:
            norm_lf = sg._normalize_any_path(str(lf))
            head_accepted_by_file.setdefault(norm_lf, []).append(hadr)

    def _adrs_locking_union(cand_path: str) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        for a in sg.adrs_locking_file(cand_path):
            by_id[a["id"]] = a
        norm_c = sg._normalize_any_path(cand_path)
        for a in head_accepted_by_file.get(norm_c, []):
            by_id.setdefault(a["id"], a)
        return list(by_id.values())

    locked_hits: list[dict[str, Any]] = []
    unapproved_hits: list[dict[str, Any]] = []
    approved_hits: list[dict[str, Any]] = []

    for scope, ent in all_entries:
        status = ent["status"]
        old_rel = ent["old_path"]
        new_rel = ent["new_path"]
        prefix = "global:" if scope == "global" else ""
        check_paths: list[tuple[str, str]] = []
        if old_rel == new_rel:
            check_paths.append(("path", f"{prefix}{new_rel}"))
        else:
            check_paths.append(("old_path", f"{prefix}{old_rel}"))
            check_paths.append(("new_path", f"{prefix}{new_rel}"))

        is_in_place_policies = (
            scope == "workspace"
            and old_rel == new_rel == "governance/policies.yaml"
            and not status.startswith(("D", "R"))
        )
        if is_in_place_policies and not policies_loaded:
            policies_loaded = True
            if (workspace / ".git").exists() and _git_has_head(workspace):
                head_policies_cache = _git_show_yaml(workspace, "HEAD:governance/policies.yaml")
            cur_policies_cache = _read_adr_at_target(workspace, "governance/policies.yaml", staged=staged)

        is_in_place_yaml = (
            scope == "workspace"
            and old_rel == new_rel
            and new_rel.endswith((".yaml", ".yml"))
            and not status.startswith(("D", "R"))
        )

        hit_adrs_by_id: dict[str, dict[str, Any]] = {}
        matched_paths: list[str] = []
        for tag, cand in check_paths:
            adrs = _adrs_locking_union(cand)
            if adrs:
                matched_adrs = []
                for a in adrs:
                    if is_in_place_policies and not _policy_keys_changed(head_policies_cache, cur_policies_cache, a):
                        continue
                    if is_in_place_yaml and not is_in_place_policies:
                        fkeys_map = (a.get("locks") or {}).get("file_keys")
                        if isinstance(fkeys_map, dict) and fkeys_map:
                            if new_rel not in yaml_pair_cache:
                                h_y = (
                                    _git_show_yaml(workspace, f"HEAD:{new_rel}")
                                    if (workspace / ".git").exists() and _git_has_head(workspace)
                                    else None
                                )
                                c_y = _read_adr_at_target(workspace, new_rel, staged=staged)
                                yaml_pair_cache[new_rel] = (h_y, c_y)
                            h_y, c_y = yaml_pair_cache[new_rel]
                            if not _yaml_file_keys_changed(h_y, c_y, new_rel, a):
                                continue
                    matched_adrs.append(a)
                if matched_adrs:
                    matched_paths.append(f"{tag}:{cand}")
                for a in matched_adrs:
                    aid = a["id"]
                    if aid not in hit_adrs_by_id:
                        hit_adrs_by_id[aid] = {
                            "id": aid,
                            "title": a.get("title", ""),
                            "do_not_change_unless": a.get("do_not_change_unless", []),
                            "approved_in_diff": (aid in approved_adr_ids) or (aid in newly_added_accepted_adrs),
                        }

        # ADR 决策文件自身防篡改保护：删除、降级 status 或削减 locks.files 须受同级 accepted supersedes 审批保护
        if scope == "workspace":
            for aid, hadr in head_adrs.items():
                if str(hadr.get("status") or "").strip().lower() != "accepted":
                    continue
                hfile = hadr.get("_file", "")
                if hfile and hfile in (old_rel, new_rel):
                    cur_data = None if status.startswith("D") else _read_adr_at_target(workspace, new_rel, staged=staged)
                    head_lock_files = {sg._normalize_any_path(str(x)) for x in ((hadr.get("locks") or {}).get("files") or [])}
                    cur_lock_files = (
                        {sg._normalize_any_path(str(x)) for x in ((cur_data.get("locks") or {}).get("files") or [])}
                        if isinstance(cur_data, dict)
                        else set()
                    )
                    cur_status = str((cur_data or {}).get("status") or "").strip().lower()
                    weakened = (
                        cur_data is None
                        or cur_status != "accepted"
                        or not head_lock_files.issubset(cur_lock_files)
                    )
                    if weakened or status.startswith(("D", "R")):
                        matched_paths.append(f"adr_self_guard:{hfile}")
                        hit_adrs_by_id.setdefault(
                            aid,
                            {
                                "id": aid,
                                "title": hadr.get("title", ""),
                                "do_not_change_unless": hadr.get("do_not_change_unless", []),
                                "approved_in_diff": aid in approved_adr_ids,
                            },
                        )

        if hit_adrs_by_id:
            adr_list = list(hit_adrs_by_id.values())
            missing_ids = [a["id"] for a in adr_list if not a["approved_in_diff"]]
            display_file = (
                f"{prefix}{new_rel}" if old_rel == new_rel else f"{prefix}{old_rel} -> {prefix}{new_rel}"
            )
            hit_obj = {
                "repo": scope,
                "status": status,
                "file": display_file,
                "matched_paths": matched_paths,
                "adrs": adr_list,
                "missing_adr_approvals": missing_ids,
            }
            locked_hits.append(hit_obj)
            if missing_ids:
                unapproved_hits.append(hit_obj)
            else:
                approved_hits.append(hit_obj)

    return {
        "ok": len(git_errors) == 0,
        "staged": staged,
        "repo_statuses": repo_statuses,
        "git_errors": git_errors,
        "changed_files_count": len(all_entries),
        "has_adr_update_in_diff": has_adr_update,
        "adr_files_in_diff": adr_files_in_diff,
        "approved_adr_ids_in_diff": sorted(approved_adr_ids),
        "locked_hits": locked_hits,
        "approved_hits": approved_hits,
        "unapproved_hits": unapproved_hits,
    }


def create_new_adr(
    slug: str,
    title: str,
    domain: list[str],
    gov_dir: Path = GOV_DIR,
    supersedes: str | None = None,
) -> Path:
    adrs = load_adrs(gov_dir)
    max_num = 0
    for a in adrs:
        m = re.match(r"ADR-(\d+)", str(a.get("id", "")))
        if m:
            max_num = max(max_num, int(m.group(1)))
    next_id = f"ADR-{max_num + 1:04d}"
    clean_slug = re.sub(r"[^a-z0-9\-]+", "-", slug.lower()).strip("-") or "decision"
    out = gov_dir / "decisions" / f"{next_id}-{clean_slug}.yaml"
    dom_yaml = "\n".join(f"  - {d}" for d in (domain or ["infra"]))
    content = (
        f"id: {next_id}\n"
        f'title: "{title}"\n'
        f"status: proposed\n"
        f'date: "{dt.date.today().isoformat()}"\n'
        f"domain:\n{dom_yaml}\n"
        f'rule_summary: "TODO: 一句话写清本决策锁定的规则"\n'
        f'why: "TODO: 写清为什么要这样设计（尤其是反直觉原因与踩过的坑）"\n'
        f"invariants:\n"
        f'  - "TODO: 写清数学/工程不变式"\n'
        f"locks:\n"
        f"  policy_keys: []\n"
        f"  files: []\n"
        f"evidence:\n"
        f"  notes: \"TODO: 附上实测账单/单测/对比报告路径\"\n"
        f"do_not_change_unless:\n"
        f'  - "TODO: 写清推翻本决策所需的新实测证据与审批条件"\n'
        f"supersedes: {supersedes or 'null'}\n"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    return out


def scaffold_new_skill_entry(
    skill_id: str,
    domain: str,
    layer: str = "L3",
    scope: str = "workspace",
    summary: str = "",
) -> str:
    path_val = f".agents/skills/{skill_id}" if scope == "workspace" else f"global:{skill_id}"
    return (
        f"  - id: {skill_id}\n"
        f"    scope: {scope}\n"
        f"    path: {path_val}\n"
        f"    domain: {domain}\n"
        f"    layer: {layer}\n"
        f"    role: auxiliary\n"
        f"    status: draft\n"
        f'    last_verified: "{dt.date.today().isoformat()}"\n'
        f"    public_interface:\n"
        f'      summary: "{summary or "TODO: 填写一句话职责"}"\n'
        f"      inputs: []\n"
        f"      outputs: []\n"
        f"    relations:\n"
        f"      hard_dep: []\n"
        f"      soft_ref: []\n"
        f"      flow_next: []\n"
        f"      policy_lock: []\n"
    )
