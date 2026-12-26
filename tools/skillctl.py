"""skillctl: Skill-as-Code 统一治理控制面与低 Token 图谱查询 CLI。

常用命令：
  python -B tools/skillctl.py query "<关键词/任务/Skill>" [--budget 4500]
  python -B tools/skillctl.py read <skill#01> [<skill2#02> ...]
  python -B tools/skillctl.py compile
  python -B tools/skillctl.py inventory [--out governance/reports/initial_audit_202612.md]
  python -B tools/skillctl.py graph [--domain video-recreation] [--mermaid|--json]
  python -B tools/skillctl.py impact <target> [--change-type auto|internal|contract|policy]
  python -B tools/skillctl.py remove-check <skill_id>
  python -B tools/skillctl.py lint [--no-sop] [--json]
  python -B tools/skillctl.py adr list | show <ADR-ID> | check [--staged]
  python -B tools/skillctl.py new-adr --slug <slug> --title "<标题>" --domain <dom>
  python -B tools/skillctl.py new-skill --id <id> --domain <dom> [--scope workspace|global]
  python -B tools/skillctl.py cost-eval --baseline <a.jsonl> --candidate <b.jsonl>
  python -B tools/skillctl.py check [--staged]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("AGY_WORKSPACE_ROOT") or Path(__file__).resolve().parent.parent).resolve()
_CODE_TOOLS_DIR = Path(__file__).resolve().parent
if str(_CODE_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_CODE_TOOLS_DIR))

from skillgov.code_tree import (
    DEFAULT_CONTEXT_BUDGET,
    analyze_scoped_impact,
    build_context_closure,
    compile_code_tree,
    format_scoped_impact_text,
    load_code_tree,
    render_tree,
)
from skillgov.compiler import compile_headers, format_query_text, query_skills, read_chunks
from skillgov.cost_eval import compare_ledgers, format_comparison_markdown
from skillgov.graph import SkillGraph
from skillgov.linter import run_governance_lint
from skillgov.loader import GLOBAL_CONFIG_ROOT, GOV_DIR, WORKSPACE_ROOT, load_adrs
from skillgov.scaffold import (
    build_inventory,
    check_adr_git_diff,
    create_new_adr,
    format_inventory_markdown,
    scaffold_new_skill_entry,
)


def _resolve_roots(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    ws = Path(getattr(args, "workspace_root", None) or WORKSPACE_ROOT).resolve()
    gl = Path(getattr(args, "global_root", None) or GLOBAL_CONFIG_ROOT).resolve()
    return ws, ws / "governance", gl


def _cmd_query(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    res = query_skills(args.text, budget_bytes=args.budget, workspace=ws, gov_dir=gov, global_root=gl)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_query_text(res, budget_bytes=args.budget))
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    ws, _, gl = _resolve_roots(args)
    return read_chunks(args.ids, max_bytes=args.max_bytes, workspace=ws, global_root=gl)


def _cmd_compile(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    out = compile_headers(workspace=ws, gov_dir=gov, global_root=gl, rebuild_chunks=not args.no_chunks)
    print(f"[skillctl compile] 已编译 {out['skill_count']} 个 Skill 头文件 -> {gov / '.compiled' / 'skill_headers.json'}")
    tree_out = compile_code_tree(workspace=ws, gov_dir=gov, global_root=gl)
    warn_cnt = len(tree_out.get("warnings") or [])
    print(
        f"[skillctl compile] 已编译 {len(tree_out.get('nodes') or {})} 个漫剧代码树节点 "
        f"(告警={warn_cnt}) -> {gov / '.compiled' / 'code_tree.json'}"
    )
    return 0


def _cmd_tree(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    tree_data = load_code_tree(workspace=ws, gov_dir=gov, global_root=gl)
    text, payload = render_tree(tree_data, filter_expr=args.target, workspace=ws, global_root=gl)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text)
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    res = build_context_closure(
        args.query,
        page=args.page,
        budget_bytes=args.budget,
        workspace=ws,
        gov_dir=gov,
        global_root=gl,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["rendered_text"])
    return 0


def _cmd_inventory(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    inv = build_inventory(workspace=ws, gov_dir=gov, global_root=gl)
    if args.json:
        text = json.dumps(inv, ensure_ascii=False, indent=2)
    else:
        text = format_inventory_markdown(inv)
    if args.out:
        out_p = Path(args.out)
        if not out_p.is_absolute():
            out_p = ws / out_p
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8")
        print(f"[skillctl inventory] 报告已写入: {out_p}")
    else:
        print(text)
    return 0


def _cmd_graph(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    sg = SkillGraph(workspace=ws, gov_dir=gov, global_root=gl)
    if args.json:
        print(json.dumps({"skills": list(sg.skills.keys()), "rules": list(sg.rules.keys()), "edges": sg.edges}, ensure_ascii=False, indent=2))
    else:
        print(sg.export_mermaid(domain=args.domain))
    return 0


def _cmd_impact(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    res = analyze_scoped_impact(
        args.target,
        change_type=args.change_type,
        workspace=ws,
        gov_dir=gov,
        global_root=gl,
        record_receipt=True,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if res.get("kind") in ("scoped_param", "file_symbol"):
        print(format_scoped_impact_text(res))
        return 0
    print(f"=== skillctl impact: {res['target']} ({res['kind']}:{res['identifier']} | mode={res['change_type']}) ===")
    print(f"说明: {res['truncation_note']}")
    if res["hit_adrs"]:
        print("\n[!!] 命中 ADR 决策锁（严禁盲目迎合修改，必须先核对证据与用户确认）：")
        for a in res["hit_adrs"]:
            print(f"  - {a['id']} ({a['file']}): {a['title']}")
            print(f"    锁规: {a['rule_summary']}")
            for cond in a["do_not_change_unless"]:
                print(f"    推翻条件: {cond}")
    print(f"\n[1] 直接关联 Skill ({len(res['seed_skills'])}): {', '.join(res['seed_skills']) or '无'}")
    print(f"[2] 强关联必同步 hard_dep ({len(res['must_sync_hard_dep'])}):")
    for x in res["must_sync_hard_dep"]:
        print(f"  - {x['skill']} ({x['direction']}): {x['reason']}")
    print(f"[3] 弱关联接口联动 soft_ref ({len(res['interface_soft_ref'])}):")
    for x in res["interface_soft_ref"]:
        print(f"  - {x['skill']} ({x['direction']}): {x['reason']}")
    print(f"[4] SOP 推进交接对齐 flow_next ({len(res['handoff_flow_next'])}):")
    for x in res["handoff_flow_next"]:
        print(f"  - {x['skill']} ({x['direction']}) | 产物: {x['artifacts']} | 契约: {x['handoff_contract']}")
    if res["related_rules"]:
        print(f"[5] 关联规则 Rules: {', '.join(res['related_rules'])}")
    if res["related_contracts"]:
        print(f"[6] 关联契约 Contracts: {', '.join(res['related_contracts'])}")
    if res.get("static_edges"):
        print(f"[7] 代码树静态导入边 ({len(res['static_edges'])}):")
        for e in res["static_edges"][:10]:
            print(f"  - {e['src']} -> {e['dst']}")
    if res.get("dynamic_edges"):
        print(f"[8] 代码树显式动态边 ({len(res['dynamic_edges'])}):")
        for e in res["dynamic_edges"]:
            print(f"  - [{e['kind']}] {e['src']} -> {e['dst']} ({e.get('note', '')})")
    print("\n[必跑回归命令]:")
    for cmd in res["required_tests"]:
        print(f"  $ {cmd}")
    return 0


def _cmd_remove_check(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    sg = SkillGraph(workspace=ws, gov_dir=gov, global_root=gl)
    res = sg.remove_check(args.skill_id)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error')}", file=sys.stderr)
            return 2
        status = "可安全归档" if res["can_safely_remove"] else "禁止删除（存在未解绑引用）"
        print(f"=== skillctl remove-check: {res['skill_id']} -> {status} ===")
        print(f"  hard_dep 阻断入边 ({len(res['blocking_hard_dep_in'])}): {res['blocking_hard_dep_in']}")
        print(f"  flow_next 断链风险: {res['flow_chain_impact']}")
        print(f"  soft_ref 调用方 ({len(res['soft_ref_callers'])}): {res['soft_ref_callers']}")
        print(f"  rules 引用: {res['rule_references']}")
        print(f"  index.yaml 引用: {res['index_yaml_references']}")
    return 0 if res.get("can_safely_remove") else 1


def _cmd_lint(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    res = run_governance_lint(workspace=ws, gov_dir=gov, global_root=gl, include_sop_lint=not args.no_sop)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"=== skillctl lint (C14-C22 + sop_lint) ===")
        print(f"Errors: {res['error_count']} | Warnings: {res['warning_count']} | sop_lint_rc: {res['sop_lint_rc']}")
        if res["sop_lint_summary"]:
            print(f"sop_lint: {res['sop_lint_summary']}")
        for f in res["findings"]:
            print(f"  [{f['code']}][{f['severity']}] {f['location']} :: {f['message']}")
    return 0 if res["ok"] else 1


def _cmd_adr(args: argparse.Namespace) -> int:
    ws, gov, gl = _resolve_roots(args)
    if args.adr_action == "list":
        for a in load_adrs(gov):
            print(f"{a.get('id')} | {a.get('status'):10} | {a.get('title')} ({a.get('_file')})")
        return 0
    if args.adr_action == "show":
        for a in load_adrs(gov):
            if a.get("id") == args.adr_id:
                print(json.dumps(a, ensure_ascii=False, indent=2))
                return 0
        print(f"未找到 ADR: {args.adr_id}", file=sys.stderr)
        return 1
    if args.adr_action == "check":
        res = check_adr_git_diff(staged=args.staged, workspace=ws, gov_dir=gov, global_root=gl)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if res["git_errors"]:
                for err in res["git_errors"]:
                    print(f"[adr check][ERROR] git diff 失败: {err}", file=sys.stderr)
            if not res["locked_hits"]:
                print(f"[adr check] OK: 双仓 diff ({res['changed_files_count']} 项变更) 未触碰受 ADR 锁定文件。")
            else:
                print(
                    f"[adr check] 检测到 {len(res['locked_hits'])} 个受 ADR 锁定的改动文件"
                    f"（未审批={len(res['unapproved_hits'])} | diff覆盖ADR={res['approved_adr_ids_in_diff']}）："
                )
                for h in res["locked_hits"]:
                    ids = ", ".join(a["id"] for a in h["adrs"])
                    miss = ", ".join(h["missing_adr_approvals"]) or "已审批"
                    print(f"  - [{h['repo']}:{h['status']}] {h['file']} -> locked by [{ids}] (缺失审批: {miss})")
        if res["git_errors"]:
            return 1
        if args.strict and res["unapproved_hits"]:
            return 1
        return 0
    return 2


def _cmd_new_adr(args: argparse.Namespace) -> int:
    _, gov, _ = _resolve_roots(args)
    p = create_new_adr(args.slug, args.title, args.domain, gov_dir=gov, supersedes=args.supersedes)
    print(f"[skillctl new-adr] 已创建: {p}")
    return 0


def _cmd_new_skill(args: argparse.Namespace) -> int:
    snippet = scaffold_new_skill_entry(args.id, args.domain, args.layer, args.scope, args.summary)
    print("# 请将以下骨架补充四类关系边与公开接口后登记至 governance/registry.yaml，并跑 skillctl compile && skillctl check：")
    print(snippet)
    return 0


def _cmd_cost_eval(args: argparse.Namespace) -> int:
    cmp = compare_ledgers(Path(args.baseline), Path(args.candidate))
    if args.json:
        print(json.dumps(cmp, ensure_ascii=False, indent=2))
    else:
        print(format_comparison_markdown(cmp))
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    """一键本地 CI：全域 Lint (C01-C22) + 双仓 ADR 锁审计 + sop_route/hooks/skillgov 单测 + 编码红线检查。"""
    ws, gov, gl = _resolve_roots(args)
    iso_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    iso_env["AGY_WORKSPACE_ROOT"] = str(ws)
    iso_env["AGY_GLOBAL_CONFIG_ROOT"] = str(gl)
    iso_env["AGY_WORKSPACES"] = str(ws)

    failed = False
    print("[1/4] 运行全域 Lint (C14-C22 + sop_lint C01-C13)...")
    lint_res = run_governance_lint(
        workspace=ws, gov_dir=gov, global_root=gl, include_sop_lint=not args.no_sop
    )
    if not lint_res["ok"]:
        failed = True
        for f in lint_res["findings"]:
            if f["severity"] == "ERROR":
                print(f"  [FAIL][{f['code']}] {f['location']} :: {f['message']}")
    else:
        print(f"  [PASS] Lint 0 errors, {lint_res['warning_count']} warnings.")

    print("[2/4] 运行双仓 ADR 锁 diff 审计...")
    adr_res = check_adr_git_diff(staged=args.staged, workspace=ws, gov_dir=gov, global_root=gl)
    if adr_res["git_errors"]:
        failed = True
        for err in adr_res["git_errors"]:
            print(f"  [FAIL] git diff 执行异常: {err}")
    elif adr_res["unapproved_hits"]:
        tag = "[FAIL]" if args.strict_adr else "[NOTICE]"
        if args.strict_adr:
            failed = True
        for h in adr_res["unapproved_hits"]:
            miss = ",".join(h["missing_adr_approvals"])
            print(f"  {tag} 变更触及 ADR 锁定文件且缺失对应审批: [{h['repo']}:{h['status']}] {h['file']} (缺失: {miss})")
    elif adr_res["approved_hits"]:
        print(f"  [PASS] 触及 {len(adr_res['approved_hits'])} 个 ADR 锁定文件，均已在 diff 中附带对应 ADR 审批。")
    else:
        print("  [PASS] 双仓未触及受 ADR 锁定的文件。")

    test_suites = [
        ("skillgov 治理单测", ws / "tools" / "skillgov" / "tests"),
        ("core 共享契约单测 (画幅+字幕)", ws / "tools" / "core" / "tests"),
        ("libtv_mcp 计费与画幅单测", ws / "tools" / "libtv_mcp" / "tests"),
        ("全局 sop_route 单测", gl / "tools"),
        ("全局 hooks 单测", gl / "hooks"),
    ]
    print("[3/4] 运行自动化单元测试套件...")
    if not args.no_tests:
        for label, tdir in test_suites:
            if not tdir.is_dir():
                continue
            if not list(tdir.glob("test_*.py")):
                continue
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(tdir), "-p", "test_*.py"],
                cwd=str(ws),
                env=iso_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                failed = True
                print(f"  [FAIL] {label}:")
                print(proc.stderr[-1200:] or proc.stdout[-1200:])
            else:
                last = (proc.stderr.strip().splitlines() or ["OK"])[-1]
                print(f"  [PASS] {label} ({last})")
    else:
        print("  [SKIP] 按 --no-tests 跳过单元测试套件。")

    print("[4/4] 校验 read_budget_gate 编码红线与全局 JSON 合法性...")
    for jf in (gl / "hooks.json", gl / "mcp_config.json"):
        if jf.is_file():
            try:
                json.loads(jf.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                failed = True
                print(f"  [FAIL] JSON 解析失败 {jf}: {exc}")
    rbg = gl / "hooks" / "read_budget_gate.py"
    if not rbg.is_file():
        rbg = ws / "tools" / "hooks" / "read_budget_gate.py"
    if rbg.is_file():
        proc = subprocess.run(
            [sys.executable, "-B", str(rbg)],
            input="{}",
            env=iso_env,
            capture_output=True,
            text=True,
            encoding="ascii",
        )
        if proc.returncode != 0 or not proc.stdout.strip().startswith("{"):
            failed = True
            print(f"  [FAIL] read_budget_gate 空输入冒烟失败: rc={proc.returncode}")
        else:
            print("  [PASS] read_budget_gate 纯 ASCII JSON 冒烟通过。")

    print("=== skillctl check:", "PASS ===" if not failed else "FAILED ===")
    return 0 if not failed else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="skillctl", description="Skill-as-Code 统一治理与低 Token 查询 CLI")
    p.add_argument("--workspace-root", default=None, help="覆盖工作区根目录（默认读 AGY_WORKSPACE_ROOT 或当前仓）")
    p.add_argument("--global-root", default=None, help="覆盖全局配置根目录（默认读 AGY_GLOBAL_CONFIG_ROOT 或 ~/.gemini/config）")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("query", help="低 Token 一跳图谱查询")
    q.add_argument("text", help="查询关键词、触发词或 Skill ID")
    q.add_argument("--budget", type=int, default=4500)
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_query)

    rd = sub.add_parser("read", help="单次批量读取精确块或语义锚点")
    rd.add_argument("ids", nargs="+", help="块 ID（如 video-recreation-p1#01）或语义锚点")
    rd.add_argument("--max-bytes", type=int, default=24000)
    rd.set_defaults(func=_cmd_read)

    cp = sub.add_parser("compile", help="编译 Skill 头文件 (.d.json)、漫剧代码树并刷新分块索引")
    cp.add_argument("--no-chunks", action="store_true")
    cp.set_defaults(func=_cmd_compile)

    tr = sub.add_parser("tree", help="展示漫剧流程全域代码树（含状态、物理入口、单测与动态边）")
    tr.add_argument("target", nargs="?", default="manju", help="板块/域/别名过滤（默认 manju）")
    tr.add_argument("--json", action="store_true")
    tr.set_defaults(func=_cmd_tree)

    cx = sub.add_parser("context", help="Recall优先分页闭包：先锁域再排动作，首屏100%必读目录")
    cx.add_argument("query", help="能力节点ID或业务查询（如 'libtv 上传' / '少儿漫剧 剧本审计' / '漫剧前期 0agy 视频拆片'）")
    cx.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    cx.add_argument("--budget", type=int, default=DEFAULT_CONTEXT_BUDGET, help="每页展示字节预算（默认 12000）")
    cx.add_argument("--json", action="store_true")
    cx.set_defaults(func=_cmd_context)

    inv = sub.add_parser("inventory", help="全盘资产盘点")
    inv.add_argument("--out", default="")
    inv.add_argument("--json", action="store_true")
    inv.set_defaults(func=_cmd_inventory)

    gr = sub.add_parser("graph", help="导出四类强类型关系图")
    gr.add_argument("--domain", default=None)
    gr.add_argument("--json", action="store_true")
    gr.set_defaults(func=_cmd_graph)

    im = sub.add_parser("impact", help="分级影响分析（含 ADR 锁检测）")
    im.add_argument("target", help="Skill ID / Rule ID / ADR ID / Policy Key / 文件路径")
    im.add_argument("--change-type", choices=["auto", "internal", "contract", "policy"], default="auto")
    im.add_argument("--json", action="store_true")
    im.set_defaults(func=_cmd_impact)

    rm = sub.add_parser("remove-check", help="删除/废弃前全图引用计数检查")
    rm.add_argument("skill_id")
    rm.add_argument("--json", action="store_true")
    rm.set_defaults(func=_cmd_remove_check)

    ln = sub.add_parser("lint", help="运行全域 Lint (C14-C22 + sop_lint)")
    ln.add_argument("--no-sop", action="store_true")
    ln.add_argument("--json", action="store_true")
    ln.set_defaults(func=_cmd_lint)

    ad = sub.add_parser("adr", help="ADR 决策锁管理")
    ad.add_argument("adr_action", choices=["list", "show", "check"])
    ad.add_argument("adr_id", nargs="?", default="")
    ad.add_argument("--staged", action="store_true")
    ad.add_argument("--strict", action="store_true")
    ad.add_argument("--json", action="store_true")
    ad.set_defaults(func=_cmd_adr)

    na = sub.add_parser("new-adr", help="创建新 ADR 决策卡模板")
    na.add_argument("--slug", required=True)
    na.add_argument("--title", required=True)
    na.add_argument("--domain", nargs="+", default=["infra"])
    na.add_argument("--supersedes", default=None)
    na.set_defaults(func=_cmd_new_adr)

    ns = sub.add_parser("new-skill", help="输出新 Skill 登记骨架")
    ns.add_argument("--id", required=True)
    ns.add_argument("--domain", required=True)
    ns.add_argument("--layer", default="L3")
    ns.add_argument("--scope", choices=["workspace", "global"], default="workspace")
    ns.add_argument("--summary", default="")
    ns.set_defaults(func=_cmd_new_skill)

    ce = sub.add_parser("cost-eval", help="对比两份 official_gemini_ledger 账本实付成本与缓存命中率")
    ce.add_argument("--baseline", required=True)
    ce.add_argument("--candidate", required=True)
    ce.add_argument("--json", action="store_true")
    ce.set_defaults(func=_cmd_cost_eval)

    ck = sub.add_parser("check", help="一键本地 CI 门禁")
    ck.add_argument("--staged", action="store_true")
    ck.add_argument("--strict-adr", action="store_true", help="命中受 ADR 锁定文件且缺失对应审批时返回非零退出码")
    ck.add_argument("--no-sop", action="store_true", help="跳过 sop_lint 子进程")
    ck.add_argument("--no-tests", action="store_true", help="跳过单元测试套件（仅跑 Lint + ADR + 冒烟）")
    ck.set_defaults(func=_cmd_check)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
