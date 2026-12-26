#!/usr/bin/env python3
"""Decoupled CLI entry point for AGY x GPT Chief Steward (tools/chief_steward)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
import uuid
from typing import Any

# Support direct script execution: `python -B tools/chief_steward/steward_cli.py ...`
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.chief_steward import code_tree_bridge, launch_web_board, memory_store, qq_mail_watcher  # noqa: E402
from tools.chief_steward.paths import StewardPaths, resolve_paths  # noqa: E402


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def load_json(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_jsonl(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def append_jsonl(path: pathlib.Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def call_conv_service(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        raise RuntimeError("Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN in environment.")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {body}") from exc


def fetch_live_conversations(page_size: int = 50) -> dict[str, dict[str, Any]]:
    try:
        res = call_conv_service("ListConversations", {"pageSize": page_size, "includeArchived": False})
    except Exception:
        return {}
    return {c["id"]: c for c in res.get("conversations", []) if c.get("id")}


def reduce_dispatches(paths: StewardPaths) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for row in read_jsonl(paths.dispatch_jsonl):
        tid = row.get("task_id")
        if not tid:
            continue
        if tid not in by_id:
            order.append(tid)
            by_id[tid] = dict(row)
        else:
            by_id[tid].update({k: v for k, v in row.items() if v is not None})
    return [by_id[tid] for tid in order]


def extract_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        for k in ("text", "content", "response", "message", "user_request"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v
        parts = []
        for k in ("parts", "items", "blocks", "content"):
            v = obj.get(k)
            if isinstance(v, list):
                for item in v:
                    t = extract_text(item)
                    if t:
                        parts.append(t)
        return "\n".join(parts)
    if isinstance(obj, list):
        return "\n".join(t for item in obj if (t := extract_text(item)))
    return ""


def peek_transcript(paths: StewardPaths, conv_id: str, last_n: int = 4, max_chars: int = 450) -> list[dict[str, str]]:
    p = paths.brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    hits: list[dict[str, str]] = []
    for ln in reversed(lines):
        if len(hits) >= last_n:
            break
        try:
            d = json.loads(ln)
        except Exception:
            continue
        kind = d.get("type") or d.get("role") or ""
        if kind not in ("USER_INPUT", "PLANNER_RESPONSE", "user", "assistant"):
            continue
        txt = extract_text(d).strip()
        if not txt:
            continue
        if "<USER_REQUEST>" in txt and "</USER_REQUEST>" in txt:
            txt = txt.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0].strip()
        if txt == "/compact":
            continue
        hits.append({"kind": kind, "text": txt[:max_chars]})
    hits.reverse()
    return hits


def render_dashboard(
    paths: StewardPaths,
    live_convs: dict[str, dict[str, Any]] | None = None,
    tree_report: dict[str, Any] | None = None,
) -> str:
    data = load_json(paths.projects_json)
    meta = data.get("meta", {})
    projects = data.get("projects", [])
    dispatches = reduce_dispatches(paths)
    mailbox = read_jsonl(paths.mailbox_jsonl)
    live = live_convs if live_convs is not None else {}
    mstats = memory_store.memory_stats(paths)
    trep = tree_report if tree_report is not None else code_tree_bridge.inspect_code_tree(paths, run_lint=False)

    core_uri = paths.core_memory_md.as_posix()
    lines: list[str] = [
        f"# {meta.get('steward_name', '大管家总控看板')}",
        "",
        f"- **刷新时间**：`{now_iso()}`",
        f"- **总控北极星**：{meta.get('north_star', '')}",
        f"- **AGY 执行总管窗**：[总控｜大管家（Gemini×GPT）](conversation://{meta.get('steward_conv_id', '')})",
        f"- **GPT 战略总管线程**：`{meta.get('gpt_steward', {}).get('thread_id', '')}`（`{meta.get('gpt_steward', {}).get('model', '')}` · 桌面端持久直连）",
        f"- **派单策略**：`{meta.get('dispatch_policy', 'confirm_then_new_window')}`（派单前先确认任务书，确认后自动开干净新窗并收回执）",
        f"- **长期记忆状态**：有效 `{mstats['active']}` 条（含强制红线 `{mstats['redlines']}` 条）｜热核卡 `{mstats['pinned_core']}` 条（约 `{mstats['core_tokens']}/{mstats['core_token_cap']}` tokens）· [core_memory.md](file:///{core_uri})",
        "",
        "---",
        "",
        "## 一、全项目进度总览",
        "",
        "| 优先级 | ID | 项目 | 状态 | 当前阶段 | 关联活跃窗 |",
        "|---|---|---|---|---|---|",
    ]
    for p in projects:
        win_parts = []
        for w in p.get("linked_windows", []):
            cid = w["conv_id"]
            st = live.get(cid, {}).get("state", {}).get("runState", "")
            badge = "🟢跑中" if st == "RUN_STATE_RUNNING" else ("⚪待命" if st == "RUN_STATE_IDLE" else "")
            win_parts.append(f"[{w['label']}](conversation://{cid}){badge}")
        win_str = " / ".join(win_parts) if win_parts else "—"
        lines.append(
            f"| **{p['priority']}** | `{p['id']}` | {p['name']} | `{p['status']}` | {p['stage']} | {win_str} |"
        )

    lines.extend(["", "## 二、项目明细、代码树绑定与硬红线", ""])
    for p in projects:
        lines.append(f"### [{p['priority']}] {p['name']}（`{p['id']}` · `{p['status']}`）")
        lines.append(f"- **现状**：{p['progress_summary']}")
        if p.get("code_tree_nodes"):
            lines.append("- **联动代码树节点**：`" + "`, `".join(p["code_tree_nodes"]) + "`")
        if p.get("blockers"):
            lines.append("- **阻塞/注意**：" + "；".join(p["blockers"]))
        if p.get("next_actions"):
            lines.append("- **下一步**：" + " → ".join(p["next_actions"]))
        if p.get("budget_guardrail"):
            lines.append(f"- **预算/红线**：{p['budget_guardrail']}")
        if p.get("paths"):
            path_links = [f"[{pathlib.Path(x).name or x}](file:///{x.replace(os.sep, '/')})" for x in p["paths"]]
            lines.append("- **关键路径**：" + " · ".join(path_links))
        lines.append("")

    lines.extend(["---", "", "## 三、跨窗口派单台账（`dispatch.jsonl`）", ""])
    if not dispatches:
        lines.append("_暂无已派发工单。确认首批任务书后即可由 `tools/chief_steward/steward_cli.py dispatch` 自动开窗并追踪回执。_")
    else:
        lines.append("| 工单号 | 项目 | 窗口 | 状态 | 创建时间 | 回执摘要 |")
        lines.append("|---|---|---|---|---|---|")
        for d in reversed(dispatches[-20:]):
            cid = d.get("conv_id", "")
            wlink = f"[{d.get('title', cid[:8])}](conversation://{cid})" if cid else d.get("title", "")
            summary = (d.get("receipt_summary") or d.get("goal") or "").replace("|", "｜").replace("\n", " ")[:120]
            lines.append(
                f"| `{d.get('task_id')}` | `{d.get('project_id')}` | {wlink} | `{d.get('status')}` | `{d.get('created_at', '')}` | {summary} |"
            )

    lines.extend(["", "---", "", "## 四、AGY × GPT 双管家信箱（`mailbox.jsonl` 最近 10 条）", ""])
    if not mailbox:
        lines.append("_信箱为空。_")
    else:
        for m in reversed(mailbox[-10:]):
            lines.append(
                f"- **`{m.get('msg_id')}`** [{m.get('status')}] `{m.get('from')}` → `{m.get('to')}`（{m.get('ts')}）｜**{m.get('subject')}**：{m.get('body')}"
            )

    lines.extend(["", "---", ""])
    lines.extend(code_tree_bridge.format_dashboard_section(trep))

    text = "\n".join(lines).rstrip() + "\n"
    paths.dashboard_md.write_text(text, encoding="utf-8")
    return text


def cmd_status(args: argparse.Namespace, paths: StewardPaths) -> int:
    live = fetch_live_conversations() if args.live else {}
    trep = code_tree_bridge.inspect_code_tree(paths, run_lint=args.lint)
    render_dashboard(paths, live, trep)
    data = load_json(paths.projects_json)
    dispatches = reduce_dispatches(paths)
    open_mail = [m for m in read_jsonl(paths.mailbox_jsonl) if m.get("status") != "resolved"]
    mstats = memory_store.memory_stats(paths)
    sc = trep.get("status_counts") or {}
    t_badge = "OK" if trep.get("ok") else f"ALERTS={len(trep.get('alerts') or [])}/LINT_ERR={len(trep.get('lint_errors') or [])}"
    print(f"Dashboard updated: {paths.dashboard_md}")
    print(
        f"Projects: {len(data.get('projects', []))} | Live AGY windows: {len(live)} | Dispatches: {len(dispatches)} | "
        f"Open mailbox: {len(open_mail)} | Memory: {mstats['active']} active ({mstats['redlines']} redlines, core ~{mstats['core_tokens']}/{mstats['core_token_cap']} tok) | "
        f"CodeTree: {sc.get('active', 0)}/{sc.get('total', 0)} [{t_badge}]"
    )
    for p in data.get("projects", []):
        print(f"  [{p['priority']}] {p['id']:22s} ({p['status']:6s}) - {p['stage']}")
    if not trep.get("ok"):
        print("CodeTree alerts:")
        for a in trep.get("alerts") or []:
            print(f"  [WARN][{a.get('code')}] {a.get('message')}")
        for e in trep.get("lint_errors") or []:
            print(f"  [LINT][{e.get('code')}] {e.get('location')} :: {e.get('message')}")
    return 0


def cmd_tree_health(args: argparse.Namespace, paths: StewardPaths) -> int:
    node_ids: list[str] | None = None
    if args.project:
        data = load_json(paths.projects_json)
        proj = next((p for p in data.get("projects", []) if p["id"] == args.project), None)
        if not proj:
            print(f"ERROR: unknown project id '{args.project}'", file=sys.stderr)
            return 1
        node_ids = proj.get("code_tree_nodes") or []
    elif args.nodes:
        node_ids = [n.strip() for n in args.nodes.split(",") if n.strip()]

    rep = code_tree_bridge.inspect_code_tree(
        paths,
        node_ids=node_ids,
        run_lint=args.lint,
        include_sop_lint=args.sop_lint,
        include_git=args.git,
    )
    if args.json_out:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep.get("ok") else 1

    sc = rep.get("status_counts") or {}
    scope_desc = f"project={args.project}" if args.project else (f"nodes={len(node_ids)}" if node_ids else "full_tree")
    print(f"=== CodeTree Health ({scope_desc}) ===")
    print(f"Status: {'PASS' if rep.get('ok') else 'ISSUES_FOUND'} | Active nodes: {sc.get('active', 0)}/{sc.get('total', 0)} | Scoped: {rep.get('scoped_node_count', 0)}")
    if rep.get("adrs"):
        print(f"ADRs in scope: {', '.join(rep['adrs'])}")
    if rep.get("tests"):
        print(f"Linked tests ({len(rep['tests'])}): {', '.join(rep['tests'][:8])}")
    for a in rep.get("alerts") or []:
        print(f"  [ALERT][{a.get('code')}] {a.get('message')}")
    for e in rep.get("lint_errors") or []:
        print(f"  [LINT-ERROR][{e.get('code')}] {e.get('location')} :: {e.get('message')}")
    for w in (rep.get("lint_warnings") or [])[:6]:
        print(f"  [LINT-WARN][{w.get('code')}] {w.get('location')} :: {w.get('message')}")
    if args.git:
        print(f"Git dirty code files (tools/governance/.agents): {rep.get('dirty_code_files_count', 0)}")
        for ln in rep.get("dirty_code_files_sample") or []:
            print(f"  {ln}")
    return 0 if rep.get("ok") else 1


def cmd_peek(args: argparse.Namespace, paths: StewardPaths) -> int:
    items = peek_transcript(paths, args.conv_id, last_n=args.last, max_chars=args.max_chars)
    if not items:
        print(f"No transcript messages found for {args.conv_id}")
        return 0
    for idx, it in enumerate(items, 1):
        print(f"--- #{idx} [{it['kind']}] ---")
        print(it["text"])
    return 0


def cmd_dispatch(args: argparse.Namespace, paths: StewardPaths) -> int:
    if not args.confirmed:
        print("BLOCKED: dispatch_policy=confirm_then_new_window. Show the brief to the user first and pass --confirmed only after explicit user approval.", file=sys.stderr)
        return 2
    data = load_json(paths.projects_json)
    proj = next((p for p in data.get("projects", []) if p["id"] == args.project), None)
    if not proj:
        print(f"ERROR: unknown project id '{args.project}'", file=sys.stderr)
        return 1

    prompt_text = pathlib.Path(args.prompt_file).read_text(encoding="utf-8").strip()
    paths.receipts_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    existing = reduce_dispatches(paths)
    task_id = f"T-{ts_tag}-{len(existing) + 1:02d}"
    receipt_path = paths.receipts_dir / f"{task_id}.json"

    handoff_snippet = ""
    if args.from_conv:
        tail = peek_transcript(paths, args.from_conv, last_n=3, max_chars=400)
        if tail:
            chunks = "\n".join(f"- [{x['kind']}] {x['text']}" for x in tail)
            handoff_snippet = f"\n\n【自动抓取前序窗口 `{args.from_conv}` 末尾进展】\n{chunks}\n"

    mem_block = ""
    mem_res = memory_store.recall(
        query=f"{args.title} {args.goal or ''}".strip(),
        project_id=proj["id"],
        top_k=3,
        budget_tokens=args.mem_budget_tokens,
        include_redlines=True,
        include_global_redlines=True,
        paths=paths,
    )
    if mem_res["redlines"] or mem_res["matches"]:
        if mem_res["budget_exceeded"]:
            print("budget_exceeded: true | " + mem_res["estimate_note"], file=sys.stderr)
        mem_block = f"\n\n【大管家长期记忆自动注入（约 {mem_res['used_tokens']} tokens · 红线必守）】\n{mem_res['rendered']}\n"

    tree_block = ""
    if proj.get("code_tree_nodes"):
        trep = code_tree_bridge.inspect_code_tree(paths, node_ids=proj["code_tree_nodes"], run_lint=False)
        ctx = code_tree_bridge.format_dispatch_context(trep, proj["id"])
        if ctx:
            tree_block = f"\n\n{ctx}\n"

    full_prompt = (
        f"【大管家派单｜工单号 `{task_id}`｜项目 `{proj['id']}` ({proj['name']})】\n"
        f"{prompt_text}"
        f"{mem_block}"
        f"{tree_block}"
        f"{handoff_snippet}\n"
        f"---\n"
        f"【大管家回执契约（完成或遇阻停机时必做）】\n"
        f"任务结束（或遇错/需用户决策停机）时，请务必向 `{receipt_path}` 写入一个 UTF-8 JSON 回执文件，格式：\n"
        f'{{"task_id": "{task_id}", "project_id": "{proj["id"]}", "status": "done|blocked|needs_user", '
        f'"summary": "一句核心结论", "artifacts": ["绝对路径..."], "blockers": ["如有"], "next_step": "建议下一步"}}\n'
    )

    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID") or data.get("meta", {}).get("project_id", "")
    tags = ["steward-dispatched", f"project:{proj['id']}", f"task:{task_id}"]
    if args.tags:
        tags.extend([t.strip() for t in args.tags.split(",") if t.strip()])

    payload: dict[str, Any] = {
        "title": args.title,
        "model": args.model,
        "tags": tags,
        "prompt": [{"text": full_prompt}],
    }
    if project_id:
        payload["projectId"] = project_id

    res = call_conv_service("CreateConversation", payload)
    conv = res.get("conversation", {})
    new_conv_id = conv.get("id", "")
    if not new_conv_id:
        print(f"ERROR: CreateConversation returned no id: {res}", file=sys.stderr)
        return 1

    rec = {
        "event": "created",
        "task_id": task_id,
        "project_id": proj["id"],
        "title": args.title,
        "model": args.model,
        "conv_id": new_conv_id,
        "from_conv": args.from_conv or None,
        "receipt_path": str(receipt_path),
        "goal": args.goal or args.title,
        "status": "running",
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    append_jsonl(paths.dispatch_jsonl, rec)

    if not any(w.get("conv_id") == new_conv_id for w in proj.get("linked_windows", [])):
        proj.setdefault("linked_windows", []).insert(
            0, {"conv_id": new_conv_id, "label": args.title, "role": f"dispatch:{task_id}"}
        )
    data["meta"]["updated_at"] = now_iso()
    save_json(paths.projects_json, data)
    render_dashboard(paths, fetch_live_conversations())

    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_collect(_args: argparse.Namespace, paths: StewardPaths) -> int:
    dispatches = reduce_dispatches(paths)
    live = fetch_live_conversations()
    updated = 0
    for d in dispatches:
        if d.get("status") in ("done", "cancelled"):
            continue
        cid = d.get("conv_id", "")
        rpath = pathlib.Path(d.get("receipt_path", "")) if d.get("receipt_path") else None
        run_state = live.get(cid, {}).get("state", {}).get("runState")
        if not run_state and cid:
            try:
                run_state = call_conv_service("GetConversation", {"conversationId": cid}).get("state", {}).get("runState")
            except Exception:
                run_state = "UNKNOWN"

        new_status = d.get("status", "running")
        receipt_summary = d.get("receipt_summary")
        artifacts = d.get("artifacts")
        if rpath and rpath.exists():
            try:
                rdata = json.loads(rpath.read_text(encoding="utf-8"))
                new_status = rdata.get("status", "done")
                receipt_summary = rdata.get("summary", "")
                artifacts = rdata.get("artifacts", [])
            except Exception as exc:
                receipt_summary = f"receipt parse error: {exc}"
        elif run_state == "RUN_STATE_IDLE":
            tail = peek_transcript(paths, cid, last_n=1, max_chars=240)
            new_status = "idle_no_receipt"
            receipt_summary = tail[-1]["text"] if tail else "窗口已空闲但尚未写入回执"

        if new_status != d.get("status") or receipt_summary != d.get("receipt_summary"):
            append_jsonl(
                paths.dispatch_jsonl,
                {
                    "event": "collected",
                    "task_id": d["task_id"],
                    "status": new_status,
                    "run_state": run_state,
                    "receipt_summary": receipt_summary,
                    "artifacts": artifacts,
                    "updated_at": now_iso(),
                },
            )
            updated += 1
        print(f"{d['task_id']} | {d['project_id']} | {run_state} -> {new_status} | {(receipt_summary or '')[:100]}")

    render_dashboard(paths, live)
    print(f"Collected complete. Updated records: {updated}")
    return 0


def _append_mail(path: pathlib.Path, record: dict[str, Any]) -> None:
    """Serialize writers on the mailbox itself. No sidecar or window access."""
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab", buffering=0) as fh:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        # Closing this handle releases the OS lock, including on exceptions.
        fh.seek(0, os.SEEK_END)
        if fh.write(line) != len(line):
            raise OSError("incomplete mailbox write")


def cmd_mail(args: argparse.Namespace, paths: StewardPaths) -> int:
    msg_id = f"M-{dt.datetime.now(dt.timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex}"
    rec = {
        "msg_id": msg_id,
        "ts": now_iso(),
        "from": args.sender,
        "to": args.recipient,
        "type": args.msg_type,
        "subject": args.subject,
        "body": args.body,
        "status": args.status,
        "gpt_job_id": args.gpt_job_id or None,
    }
    _append_mail(paths.mailbox_jsonl, rec)
    if not args.no_refresh:
        render_dashboard(paths, fetch_live_conversations())
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_pin_self(args: argparse.Namespace, paths: StewardPaths) -> int:
    cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if not cid:
        print("ERROR: ANTIGRAVITY_CONVERSATION_ID not set", file=sys.stderr)
        return 1
    res = call_conv_service(
        "UpdateConversation",
        {
            "conversationId": cid,
            "annotations": {
                "title": args.title,
                "pinned": True,
                "tags": ["chief-steward", "roundtable"],
            },
        },
    )
    data = load_json(paths.projects_json)
    data["meta"]["steward_conv_id"] = cid
    data["meta"]["updated_at"] = now_iso()
    save_json(paths.projects_json, data)
    render_dashboard(paths, fetch_live_conversations())
    print(json.dumps({"pinned_conversation_id": cid, "title": args.title, "ok": bool(res)}, ensure_ascii=False))
    return 0


def cmd_mem_core(_args: argparse.Namespace, paths: StewardPaths) -> int:
    text = memory_store.read_core(paths)
    toks = memory_store.estimate_tokens(text)
    print(text.rstrip())
    print(f"\n[core_memory_est_tokens={toks}/{memory_store.CORE_TOKEN_CAP}]")
    return 0


def cmd_mem_search(args: argparse.Namespace, paths: StewardPaths) -> int:
    res = memory_store.recall(
        query=args.query,
        project_id=args.project,
        kind=args.kind,
        top_k=args.top,
        budget_tokens=args.budget_tokens,
        include_redlines=not args.no_redlines,
        include_global_redlines=not args.project_redlines_only,
        paths=paths,
    )
    if args.json_out:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(res["rendered"])
    if res["budget_exceeded"]:
        print("budget_exceeded: true | " + res["estimate_note"])
    print(
        f"\n[recalled: redlines={len(res['redlines'])}, matches={len(res['matches'])}, "
        f"active_total={res['total_active']}, est_tokens={res['used_tokens']}/{res['budget_tokens']}]"
    )
    return 0


def cmd_mem_add(args: argparse.Namespace, paths: StewardPaths) -> int:
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else []
    rec = memory_store.add_memory(
        kind=args.kind,
        project_id=args.project,
        title=args.title,
        summary=args.summary,
        tags=tags,
        importance=args.importance,
        evidence_path=args.evidence,
        source=args.source,
        pin_core=args.pin_core,
        supersedes=args.supersedes,
        paths=paths,
    )
    if paths.projects_json.exists():
        render_dashboard(paths, fetch_live_conversations())
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_mem_rebuild(_args: argparse.Namespace, paths: StewardPaths) -> int:
    stats = memory_store.rebuild_index(paths)
    if paths.projects_json.exists():
        render_dashboard(paths, fetch_live_conversations())
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


def cmd_mem_compact(args: argparse.Namespace, paths: StewardPaths) -> int:
    stats = memory_store.compact_memories(days=args.days, max_importance=args.max_importance, paths=paths)
    if paths.projects_json.exists():
        render_dashboard(paths, fetch_live_conversations())
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


def cmd_mail_check(args: argparse.Namespace, paths: StewardPaths) -> int:
    if args.live:
        res = qq_mail_watcher.check_qq_mail(paths, mark_seen_in_state=args.mark_seen)
    else:
        res = qq_mail_watcher.load_mail_state(paths)
    if args.json_out:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(qq_mail_watcher.format_mail_digest(res))
    return 0 if res.get("status") in ("ok", "ready_unchecked", "not_configured") else 1


def cmd_web_board(args: argparse.Namespace, paths: StewardPaths) -> int:
    if args.action == "status":
        h = launch_web_board.probe_health(args.port)
        print(json.dumps({"running": bool(h), "port": args.port, "health": h}, ensure_ascii=False, indent=2))
        return 0 if h else 1
    if args.action == "stop":
        res = launch_web_board.stop_server(paths, args.port)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    res = launch_web_board.ensure_running(paths, port=args.port, open_browser=args.open)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AGY x GPT Chief Steward CLI (decoupled from state)")
    parser.add_argument("--workspace", default="", help="Override workspace root directory")
    parser.add_argument("--state-dir", default="", help="Override runtime state directory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Refresh dashboard.md with live windows and code-tree health")
    p_st.add_argument("--live", action="store_true")
    p_st.add_argument("--lint", action="store_true", help="Also run C14-C22 governance lint")
    p_st.set_defaults(func=cmd_status)

    p_th = sub.add_parser("tree-health", help="Inspect Manju code-tree health and governance lint")
    p_th.add_argument("--project", default="", help="Scope to a project's linked code_tree_nodes")
    p_th.add_argument("--nodes", default="", help="Comma-separated code-tree node IDs")
    p_th.add_argument("--lint", action="store_true", help="Run C14-C22 governance lint")
    p_th.add_argument("--sop-lint", action="store_true", help="Also run video-recreation C01-C13 sop_lint")
    p_th.add_argument("--git", action="store_true", help="Include git dirty code files summary")
    p_th.add_argument("--json", dest="json_out", action="store_true")
    p_th.set_defaults(func=cmd_tree_health)

    p_pk = sub.add_parser("peek", help="Peek tail turns of another AGY conversation")
    p_pk.add_argument("conv_id")
    p_pk.add_argument("--last", type=int, default=4)
    p_pk.add_argument("--max-chars", type=int, default=450)
    p_pk.set_defaults(func=cmd_peek)

    p_dp = sub.add_parser("dispatch", help="Create a new AGY worker window with memory, code-tree context, and receipt contract")
    p_dp.add_argument("--project", required=True)
    p_dp.add_argument("--title", required=True)
    p_dp.add_argument("--prompt-file", required=True)
    p_dp.add_argument("--goal", default="")
    p_dp.add_argument("--model", default="flash")
    p_dp.add_argument("--from-conv", default="")
    p_dp.add_argument("--tags", default="")
    p_dp.add_argument("--mem-budget-tokens", type=int, default=550)
    p_dp.add_argument("--confirmed", action="store_true", help="Required after explicit user approval")
    p_dp.set_defaults(func=cmd_dispatch)

    p_cl = sub.add_parser("collect", help="Collect run states and completion receipts for open dispatches")
    p_cl.set_defaults(func=cmd_collect)

    p_ml = sub.add_parser("mail", help="Append a message to AGY <-> GPT mailbox.jsonl")
    p_ml.add_argument("--from", dest="sender", required=True, choices=["agy_steward", "gpt_steward", "user"])
    p_ml.add_argument("--to", dest="recipient", required=True, choices=["agy_steward", "gpt_steward", "user", "both"])
    p_ml.add_argument("--type", dest="msg_type", default="sync", choices=["sync", "proposal", "decision", "dispatch_request"])
    p_ml.add_argument("--subject", required=True)
    p_ml.add_argument("--body", required=True)
    p_ml.add_argument("--status", default="synced", choices=["open", "synced", "resolved"])
    p_ml.add_argument("--gpt-job-id", default="")
    p_ml.add_argument("--no-refresh", action="store_true", help="Append only, no live queries or dashboard writes")
    p_ml.set_defaults(func=cmd_mail)

    p_pn = sub.add_parser("pin-self", help="Rename and pin the current AGY conversation as Chief Steward")
    p_pn.add_argument("--title", default="总控｜大管家（Gemini×GPT）")
    p_pn.set_defaults(func=cmd_pin_self)

    p_mc = sub.add_parser("mem-core", help="Print Layer-1 hot core memory card and token usage")
    p_mc.set_defaults(func=cmd_mem_core)

    p_ms = sub.add_parser("mem-search", help="Recall mandatory redlines + Top-K long-term memories within token budget")
    p_ms.add_argument("query", nargs="?", default="")
    p_ms.add_argument("--project", default="")
    p_ms.add_argument("--kind", default="", choices=("",) + memory_store.VALID_KINDS)
    p_ms.add_argument("--top", type=int, default=5)
    p_ms.add_argument("--budget-tokens", type=int, default=900)
    p_ms.add_argument("--no-redlines", action="store_true")
    p_ms.add_argument("--project-redlines-only", action="store_true")
    p_ms.add_argument("--json", dest="json_out", action="store_true")
    p_ms.set_defaults(func=cmd_mem_search)

    p_ma = sub.add_parser("mem-add", help="Add a durable long-term memory (supports --supersedes and --pin-core)")
    p_ma.add_argument("--kind", required=True, choices=memory_store.VALID_KINDS)
    p_ma.add_argument("--project", default="global")
    p_ma.add_argument("--title", required=True)
    p_ma.add_argument("--summary", required=True)
    p_ma.add_argument("--tags", default="")
    p_ma.add_argument("--importance", type=int, default=3)
    p_ma.add_argument("--evidence", default="")
    p_ma.add_argument("--source", default="agy_steward", choices=memory_store.VALID_SOURCES)
    p_ma.add_argument("--pin-core", action="store_true")
    p_ma.add_argument("--supersedes", default="")
    p_ma.set_defaults(func=cmd_mem_add)

    p_mr = sub.add_parser("mem-rebuild", help="Rebuild SQLite FTS5 index and core_memory.md from memories.jsonl")
    p_mr.set_defaults(func=cmd_mem_rebuild)

    p_mk = sub.add_parser("mem-compact", help="Archive stale low-importance episodic memories")
    p_mk.add_argument("--days", type=int, default=30)
    p_mk.add_argument("--max-importance", type=int, default=2)
    p_mk.set_defaults(func=cmd_mem_compact)

    p_mchk = sub.add_parser("mail-check", help="Check QQ Mail read-only IMAP watcher status or run live poll")
    p_mchk.add_argument("--live", action="store_true", help="Perform live read-only IMAP INBOX poll")
    p_mchk.add_argument("--mark-seen", action="store_true", help="Mark polled UIDs as seen in local state")
    p_mchk.add_argument("--json", dest="json_out", action="store_true")
    p_mchk.set_defaults(func=cmd_mail_check)

    p_wb = sub.add_parser("web-board", help="Start, inspect, or stop the persistent local web dashboard")
    p_wb.add_argument("action", choices=["start", "status", "stop"], default="start", nargs="?")
    p_wb.add_argument("--port", type=int, default=launch_web_board.DEFAULT_PORT)
    p_wb.add_argument("--open", action="store_true", help="Open browser tab after starting")
    p_wb.set_defaults(func=cmd_web_board)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = resolve_paths(
        workspace=args.workspace or None,
        state_dir=args.state_dir or None,
    )
    return args.func(args, paths)


if __name__ == "__main__":
    raise SystemExit(main())
