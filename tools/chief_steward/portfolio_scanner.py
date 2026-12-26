#!/usr/bin/env python3
"""Live disk, G-drive, Steward runtime, and decision aggregator for Chief Steward Web Board."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.chief_steward import memory_store, qq_mail_watcher  # noqa: E402
from tools.chief_steward.paths import StewardPaths  # noqa: E402

VALID_DECISIONS = ("", "prioritize", "hold", "archive")

# Safe allowlist roots for one-click Explorer open from the local dashboard
ALLOWED_OPEN_ROOTS: tuple[pathlib.Path, ...] = (
    _REPO_ROOT,
    pathlib.Path.home() / "Desktop",
)

# Configure local live-disk probes via probe_defs or your private runtime config.
LIVE_PROBE_DEFS: tuple[dict[str, Any], ...] = ()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def _read_json_safe(path: pathlib.Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _read_jsonl_safe(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _write_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def is_allowed_open_path(
    target: str,
    allowed_roots: tuple[pathlib.Path, ...] = ALLOWED_OPEN_ROOTS,
) -> tuple[bool, pathlib.Path | None, str]:
    raw = (target or "").strip()
    if not raw:
        return False, None, "路径为空"
    try:
        resolved = pathlib.Path(raw).expanduser().resolve()
    except Exception as exc:
        return False, None, f"非法路径: {exc}"

    if not resolved.exists():
        return False, None, f"路径不存在: {resolved}"

    for root in allowed_roots:
        try:
            resolved.relative_to(root.resolve())
            return True, resolved, ""
        except ValueError:
            continue
    return False, None, "目标路径不在大管家安全白名单根目录内"


def load_decisions(paths: StewardPaths) -> dict[str, Any]:
    default = {
        "schema_version": "1.0",
        "updated_at": "",
        "shows": {},
        "triage": {},
    }
    raw = _read_json_safe(paths.board_decisions_json, default)
    if not isinstance(raw, dict):
        return default
    return {
        "schema_version": "1.0",
        "updated_at": str(raw.get("updated_at") or ""),
        "shows": dict(raw.get("shows") or {}) if isinstance(raw.get("shows"), dict) else {},
        "triage": dict(raw.get("triage") or {}) if isinstance(raw.get("triage"), dict) else {},
    }


def save_decisions(paths: StewardPaths, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge and atomically persist user decisions & notes to board_decisions.json."""
    cur = load_decisions(paths)
    shows_map: dict[str, dict[str, Any]] = dict(cur["shows"])
    triage_map: dict[str, dict[str, Any]] = dict(cur["triage"])

    if isinstance(patch.get("shows"), dict):
        for sid, entry in patch["shows"].items():
            sid_s = str(sid).strip()[:64]
            if not sid_s or not isinstance(entry, dict):
                continue
            dec = str(entry.get("decision", "")).strip()
            if dec not in VALID_DECISIONS:
                raise ValueError(f"Invalid decision value: {dec!r}")
            note = str(entry.get("note", "")).strip()[:600]
            if not dec and not note:
                shows_map.pop(sid_s, None)
            else:
                shows_map[sid_s] = {
                    "decision": dec,
                    "note": note,
                    "updated_at": now_iso(),
                }

    if isinstance(patch.get("triage"), dict):
        for tid, entry in patch["triage"].items():
            tid_s = str(tid).strip()[:64]
            if not tid_s or not isinstance(entry, dict):
                continue
            done = bool(entry.get("done", False))
            note = str(entry.get("note", "")).strip()[:400]
            if not done and not note:
                triage_map.pop(tid_s, None)
            else:
                triage_map[tid_s] = {
                    "done": done,
                    "note": note,
                    "updated_at": now_iso(),
                }

    result = {
        "schema_version": "1.0",
        "updated_at": now_iso(),
        "shows": shows_map,
        "triage": triage_map,
    }
    _write_json_atomic(paths.board_decisions_json, result)
    return result


def _run_single_probe(defn: dict[str, Any]) -> dict[str, Any]:
    target = pathlib.Path(defn["path"])
    out: dict[str, Any] = {
        "id": defn["id"],
        "show_id": defn["show_id"],
        "label": defn["label"],
        "path": str(target),
        "exists": False,
        "count": 0,
        "latest_mtime": "",
        "sample_names": [],
        "sync_done_eps": bool(defn.get("sync_done_eps", False)),
    }
    try:
        if not target.exists() or not target.is_dir():
            return out
        out["exists"] = True
        mode = defn.get("mode", "entry_count")
        exts = tuple(e.lower() for e in (defn.get("exts") or ()))
        prefix = str(defn.get("prefix") or "").lower()

        matched: list[tuple[float, str]] = []
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name.lower() == "desktop.ini":
                    continue
                if mode == "ext_count":
                    if not entry.is_file():
                        continue
                    if exts and not name.lower().endswith(exts):
                        continue
                elif mode == "dir_count":
                    if not entry.is_dir():
                        continue
                    if prefix and not name.lower().startswith(prefix):
                        continue
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    mtime = 0.0
                matched.append((mtime, name))

        matched.sort(key=lambda x: x[0], reverse=True)
        out["count"] = len(matched)
        out["sample_names"] = [name for _, name in matched[:5]]
        if matched and matched[0][0] > 0:
            latest_dt = dt.datetime.fromtimestamp(
                matched[0][0], tz=dt.timezone(dt.timedelta(hours=8))
            )
            out["latest_mtime"] = latest_dt.strftime("%Y-%m-%d %H:%M")
    except OSError as exc:
        out["error"] = str(exc)[:120]
    return out


def _reduce_dispatches(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for r in rows:
        tid = r.get("task_id")
        if not tid:
            continue
        if tid not in by_id:
            order.append(tid)
            by_id[tid] = dict(r)
        else:
            by_id[tid].update({k: v for k, v in r.items() if v is not None})
    return [by_id[tid] for tid in order]


def _fallback_shows_from_projects(projects_data: dict[str, Any]) -> list[dict[str, Any]]:
    shows: list[dict[str, Any]] = []
    for p in projects_data.get("projects") or []:
        if not isinstance(p, dict):
            continue
        shows.append(
            {
                "id": str(p.get("id", "unknown")),
                "title": str(p.get("name", p.get("id", "Untitled"))),
                "alias": str(p.get("category", "")),
                "priority": str(p.get("priority", "P2")),
                "stage": "producing_launch" if p.get("status") == "active" else "incubating",
                "activeFocus": p.get("status") == "active",
                "track": str(p.get("category", "项目")),
                "aspect": "",
                "rightsLabel": "",
                "rightsTone": "neutral",
                "totalEps": 0,
                "doneEps": 0,
                "onlineEps": 0,
                "unitNote": "",
                "currentHeadline": str(p.get("progress_summary", "")),
                "blocker": "",
                "nextAction": "",
                "redline": "",
                "funnel": {"script": 0, "storyboard": 0, "video": 0, "final": 0, "online": 0},
                "windows": [
                    {"id": str(w), "label": str(w)}
                    for w in (p.get("linked_windows") or [])
                    if isinstance(w, str)
                ],
                "paths": [],
                "episodes": [],
            }
        )
    return shows


def scan_portfolio(
    paths: StewardPaths,
    *,
    live_disk: bool = True,
    probe_defs: tuple[dict[str, Any], ...] = LIVE_PROBE_DEFS,
) -> dict[str, Any]:
    """Assemble full live snapshot for the persistent web dashboard."""
    projects_data = _read_json_safe(paths.projects_json, {})
    catalog_data = _read_json_safe(paths.portfolio_catalog_json, {})
    dispatches = _reduce_dispatches(_read_jsonl_safe(paths.dispatch_jsonl))
    mailbox = _read_jsonl_safe(paths.mailbox_jsonl)
    decisions = load_decisions(paths)
    mail_state = qq_mail_watcher.load_mail_state(paths)

    try:
        mstats = memory_store.memory_stats(paths)
    except Exception:
        mstats = {"active": 0, "core": 0, "total": 0}

    shows: list[dict[str, Any]] = []
    if isinstance(catalog_data.get("shows"), list) and catalog_data["shows"]:
        shows = [dict(s) for s in catalog_data["shows"] if isinstance(s, dict)]
    else:
        shows = _fallback_shows_from_projects(projects_data)

    triage: list[dict[str, Any]] = [
        dict(t) for t in (catalog_data.get("triage") or []) if isinstance(t, dict)
    ]

    probes: list[dict[str, Any]] = []
    probes_by_show: dict[str, list[dict[str, Any]]] = {}
    if live_disk:
        for defn in probe_defs:
            pr = _run_single_probe(defn)
            probes.append(pr)
            probes_by_show.setdefault(pr["show_id"], []).append(pr)

    # Overlay live probes and decisions onto shows
    dec_shows = decisions.get("shows") or {}
    dec_triage = decisions.get("triage") or {}
    total_done_eps = 0
    total_online_eps = 0
    stage_counts: dict[str, int] = {}
    active_focus_count = 0

    for s in shows:
        sid = str(s.get("id", ""))
        s_probes = probes_by_show.get(sid, [])
        s["liveProbes"] = s_probes
        for pr in s_probes:
            if pr.get("sync_done_eps") and pr.get("exists") and pr.get("count", 0) > 0:
                s["doneEps"] = int(pr["count"])
                if isinstance(s.get("funnel"), dict):
                    s["funnel"] = dict(s["funnel"])
                    s["funnel"]["final"] = max(int(s["funnel"].get("final", 0)), int(pr["count"]))

        user_dec = dec_shows.get(sid) or {}
        s["userDecision"] = str(user_dec.get("decision") or "")
        s["userNote"] = str(user_dec.get("note") or "")
        s["userUpdatedAt"] = str(user_dec.get("updated_at") or "")

        total_done_eps += int(s.get("doneEps") or 0)
        total_online_eps += int(s.get("onlineEps") or 0)
        st = str(s.get("stage") or "incubating")
        stage_counts[st] = stage_counts.get(st, 0) + 1
        if s.get("activeFocus"):
            active_focus_count += 1

    triage_done_count = 0
    for item in triage:
        tid = str(item.get("id", ""))
        td = dec_triage.get(tid) or {}
        item["done"] = bool(td.get("done", False))
        item["userNote"] = str(td.get("note") or "")
        if item["done"]:
            triage_done_count += 1

    open_dispatches = [d for d in dispatches if d.get("status") not in ("done", "completed", "archived")]
    open_mailbox = [m for m in mailbox if m.get("status") == "open"]

    meta = projects_data.get("meta") if isinstance(projects_data.get("meta"), dict) else {}
    return {
        "schema_version": "1.0",
        "generated_at": now_iso(),
        "live_disk_scanned": live_disk,
        "summary": {
            "total_shows": len(shows),
            "active_focus_shows": active_focus_count,
            "total_done_eps": total_done_eps,
            "total_online_eps": total_online_eps,
            "triage_total": len(triage),
            "triage_open": len(triage) - triage_done_count,
            "triage_done": triage_done_count,
            "decisions_marked": len(dec_shows),
            "stage_counts": stage_counts,
            "mail_priority_count": int(mail_state.get("priority_count") or 0),
            "mail_new_priority_count": int(mail_state.get("new_priority_count") or 0),
            "mail_unread_priority_count": int(mail_state.get("unread_priority_count") or 0),
        },
        "steward": {
            "name": str(meta.get("steward_name") or "AGY×GPT 双管家总控台"),
            "north_star": str(meta.get("north_star") or "60-90天跑通月净现金流 ¥5,000-¥6,000，反哺自由创作"),
            "steward_conv_id": str(meta.get("steward_conv_id") or ""),
            "projects_count": len(projects_data.get("projects") or []),
            "dispatches_total": len(dispatches),
            "dispatches_open": len(open_dispatches),
            "open_mailbox": len(open_mailbox),
            "memory_active": int(mstats.get("active", 0)),
            "recent_dispatches": dispatches[-12:][::-1],
        },
        "shows": shows,
        "triage": triage,
        "decisions": decisions,
        "live_probes": probes,
        "mail": mail_state,
    }


def render_decisions_markdown(snapshot: dict[str, Any]) -> str:
    label_map = {
        "prioritize": "🟢 优先推进",
        "hold": "🟡 暂缓观察",
        "archive": "⚪ 归档封存",
    }
    lines = [
        f"# 大管家节目分诊与决策同步单（{snapshot.get('generated_at', '')}）",
        "",
        "## 一、已标记节目决策",
    ]
    marked = [s for s in (snapshot.get("shows") or []) if s.get("userDecision") or s.get("userNote")]
    if not marked:
        lines.append("- （暂未标记节目决策）")
    else:
        for s in marked:
            badge = label_map.get(s.get("userDecision", ""), "📝 仅备注")
            note = f"｜备注：{s['userNote']}" if s.get("userNote") else ""
            lines.append(f"- **{s['title']}** → {badge}{note}")

    lines.append("")
    lines.append("## 二、待拍板事项勾选状态")
    for t in snapshot.get("triage") or []:
        box = "x" if t.get("done") else " "
        note = f"（备注：{t['userNote']}）" if t.get("userNote") else ""
        lines.append(f"- [{box}] {t.get('title', '')}{note}")

    mail = snapshot.get("mail") or {}
    prio = mail.get("priority_messages") or []
    if prio:
        lines.append("")
        lines.append("## 三、QQ 邮箱重点来信摘要（只读）")
        for m in prio[:5]:
            lines.append(f"- [{m.get('category_label')}] {m.get('date')} · {m.get('from_name')} · {m.get('subject')}")

    return "\n".join(lines) + "\n"
