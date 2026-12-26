"""Zero-dependency 3-layer token-budgeted long-term memory store for AGY x GPT Chief Steward.

Layer 1: <state>/memory/core_memory.md (pinned invariants, hard cap <= 700 est. tokens)
Layer 2: <state>/memory/memories.jsonl (unique source of truth) + memory.sqlite (rebuildable FTS5 + CJK bigram index)
Layer 3: Token-budgeted recall (mandatory redline hit outside Top-K + ranked Top-K active memories)
"""

from __future__ import annotations

import datetime as dt
import json
import math
import pathlib
import re
import sqlite3
from typing import Any

from .paths import StewardPaths, resolve_paths

VALID_KINDS = ("redline", "preference", "decision", "lesson", "fact", "client")
VALID_STATUSES = ("active", "superseded", "archived")
VALID_SOURCES = ("user", "agy_steward", "gpt_steward", "receipt")
CORE_TOKEN_CAP = 700

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"(?i)(api[_-]?key|secret[_-]?key|password|csrf[_-]?token)\s*[:=]\s*\S+"),
)
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
ALNUM_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef")
    other = len(text) - cjk
    return max(1, math.ceil(cjk * 1.2 + other * 0.3))


def make_search_tokens(text: str) -> str:
    if not text:
        return ""
    tokens: list[str] = []
    for w in ALNUM_WORD_RE.findall(text.lower()):
        tokens.append(w)
    for run in CJK_RUN_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return " ".join(tokens)


def check_no_secrets(text: str) -> None:
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            raise ValueError("Refused to store potential secret/API key in long-term memory.")


def read_raw_events(paths: StewardPaths | None = None) -> list[dict[str, Any]]:
    p = paths or resolve_paths()
    if not p.memories_jsonl.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in p.memories_jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def append_event(rec: dict[str, Any], paths: StewardPaths | None = None) -> None:
    p = paths or resolve_paths()
    p.memory_dir.mkdir(parents=True, exist_ok=True)
    with p.memories_jsonl.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def reduce_memories(paths: StewardPaths | None = None) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for row in read_raw_events(paths):
        mid = row.get("mem_id")
        if not mid:
            continue
        if mid not in by_id:
            order.append(mid)
            by_id[mid] = dict(row)
        else:
            by_id[mid].update({k: v for k, v in row.items() if v is not None})
    return [by_id[mid] for mid in order]


def render_core_memory(
    memories: list[dict[str, Any]] | None = None,
    paths: StewardPaths | None = None,
    *, persist: bool = True,
) -> tuple[str, int]:
    p = paths or resolve_paths()
    items = memories if memories is not None else reduce_memories(p)
    pinned = [m for m in items if m.get("status") == "active" and m.get("pin_core")]
    pinned.sort(key=lambda m: (0 if m.get("kind") == "redline" else 1, -int(m.get("importance", 3)), m.get("mem_id", "")))

    lines = [
        "# 大管家热核记忆卡（Core Memory · 硬上限 ≤ 700 Tokens）",
        "",
        f"- 更新：`{now_iso()}`｜常驻条目：`{len(pinned)}` 条（非红线长尾认知请走 `tools/chief_steward/steward_cli.py mem-search` 按需精取）",
        "",
    ]
    redlines = [m for m in pinned if m.get("kind") == "redline"]
    others = [m for m in pinned if m.get("kind") != "redline"]

    if redlines:
        lines.append("## 强制红线（不可突破）")
        for m in redlines:
            lines.append(f"- **[{m['mem_id']}|{m['project_id']}] {m['title']}**：{m['summary']}")
        lines.append("")

    if others:
        lines.append("## 核心偏好与北极星")
        for m in others:
            lines.append(f"- **[{m['mem_id']}|{m['project_id']}] {m['title']}**：{m['summary']}")
        lines.append("")

    text = "\n".join(lines).rstrip() + "\n"
    toks = estimate_tokens(text)
    if persist:
        p.memory_dir.mkdir(parents=True, exist_ok=True)
        p.core_memory_md.write_text(text, encoding="utf-8")
    return text, toks


def rebuild_index(paths: StewardPaths | None = None) -> dict[str, int]:
    p = paths or resolve_paths()
    p.memory_dir.mkdir(parents=True, exist_ok=True)
    memories = reduce_memories(p)
    tmp_db = p.memory_sqlite.with_suffix(".sqlite.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    con = sqlite3.connect(str(tmp_db))
    try:
        _populate(con, memories)
    finally:
        con.close()

    tmp_db.replace(p.memory_sqlite)
    _, core_tokens = render_core_memory(memories, p)
    active_count = sum(1 for m in memories if m.get("status") == "active")
    pinned_count = sum(1 for m in memories if m.get("status") == "active" and m.get("pin_core"))
    return {
        "total": len(memories),
        "active": active_count,
        "pinned_core": pinned_count,
        "core_tokens": core_tokens,
    }


def _populate(con: sqlite3.Connection, memories: list[dict[str, Any]]) -> None:
    con.execute(
        """
        CREATE TABLE memories (
            mem_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            project_id TEXT NOT NULL,
            importance INTEGER NOT NULL,
            status TEXT NOT NULL,
            supersedes TEXT,
            pin_core INTEGER NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            evidence_path TEXT,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    con.execute(
        """
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            mem_id UNINDEXED,
            title_tok,
            summary_tok,
            tags_tok,
            tokenize='unicode61'
        )
        """
    )
    for m in memories:
        tags = m.get("tags") or []
        tags_str = " ".join(tags)
        con.execute(
            """
            INSERT INTO memories (
                mem_id, kind, project_id, importance, status, supersedes, pin_core,
                title, summary, tags_json, evidence_path, source, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                m["mem_id"],
                m.get("kind", "fact"),
                m.get("project_id", "global"),
                int(m.get("importance", 3)),
                m.get("status", "active"),
                m.get("supersedes"),
                1 if m.get("pin_core") else 0,
                m.get("title", ""),
                m.get("summary", ""),
                json.dumps(tags, ensure_ascii=False),
                m.get("evidence_path") or "",
                m.get("source", "agy_steward"),
                m.get("created_at", now_iso()),
                m.get("updated_at", now_iso()),
            ),
        )
        con.execute(
            "INSERT INTO memories_fts (mem_id, title_tok, summary_tok, tags_tok) VALUES (?, ?, ?, ?)",
            (
                m["mem_id"],
                make_search_tokens(m.get("title", "")),
                make_search_tokens(m.get("summary", "")),
                make_search_tokens(tags_str + " " + m.get("project_id", "")),
            ),
        )
    con.commit()


def _fresh(p: StewardPaths, artifact: pathlib.Path) -> bool:
    return (p.memories_jsonl.is_file() and artifact.is_file()
            and artifact.stat().st_mtime_ns >= p.memories_jsonl.stat().st_mtime_ns)


def read_core(p: StewardPaths) -> str:
    if _fresh(p, p.core_memory_md):
        return p.core_memory_md.read_text(encoding="utf-8")
    return render_core_memory(paths=p, persist=False)[0]


def _reader(p: StewardPaths) -> sqlite3.Connection:
    # The writer publishes a complete, closed database by atomic replacement.
    cached = _fresh(p, p.memory_sqlite)
    if cached:
        con = sqlite3.connect(p.memory_sqlite.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    else:
        con = sqlite3.connect(":memory:")
    try:
        con.execute("PRAGMA temp_store=MEMORY")
        if not cached:
            _populate(con, reduce_memories(p))
        con.execute("PRAGMA query_only=ON")
        return con
    except Exception:
        con.close()
        raise


def add_memory(
    *,
    kind: str,
    project_id: str,
    title: str,
    summary: str,
    tags: list[str] | None = None,
    importance: int = 3,
    evidence_path: str = "",
    source: str = "agy_steward",
    pin_core: bool = False,
    supersedes: str = "",
    paths: StewardPaths | None = None,
) -> dict[str, Any]:
    p = paths or resolve_paths()
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid kind '{kind}', must be one of {VALID_KINDS}")
    if source not in VALID_SOURCES:
        raise ValueError(f"Invalid source '{source}', must be one of {VALID_SOURCES}")
    importance = max(1, min(5, int(importance)))
    check_no_secrets(title + "\n" + summary)

    existing = reduce_memories(p)
    if pin_core:
        projected = [m for m in existing if m.get("status") == "active" and m.get("pin_core") and m.get("mem_id") != supersedes]
        projected_lines = [f"- **[{m['mem_id']}|{m['project_id']}] {m['title']}**：{m['summary']}" for m in projected]
        projected_lines.append(f"- **[NEW|{project_id}] {title}**：{summary}")
        est = estimate_tokens("\n".join(projected_lines)) + 65
        if est > CORE_TOKEN_CAP:
            raise ValueError(
                f"core_memory.md token cap exceeded ({est} > {CORE_TOKEN_CAP} est. tokens). "
                "Demote or supersede an existing pinned item before pinning a new one."
            )

    ts = now_iso()
    if supersedes:
        if not any(m.get("mem_id") == supersedes for m in existing):
            raise ValueError(f"supersedes target '{supersedes}' not found")
        append_event({"mem_id": supersedes, "status": "superseded", "pin_core": False, "updated_at": ts}, p)

    seq = len(existing) + 1
    mem_id = f"MEM-{seq:04d}"
    rec = {
        "mem_id": mem_id,
        "kind": kind,
        "project_id": project_id or "global",
        "importance": importance,
        "status": "active",
        "supersedes": supersedes or None,
        "pin_core": bool(pin_core),
        "title": title.strip(),
        "summary": summary.strip(),
        "tags": [t.strip() for t in (tags or []) if t.strip()],
        "evidence_path": evidence_path.strip(),
        "source": source,
        "created_at": ts,
        "updated_at": ts,
    }
    append_event(rec, p)
    stats = rebuild_index(p)
    rec["_stats"] = stats
    return rec


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "mem_id": row["mem_id"],
        "kind": row["kind"],
        "project_id": row["project_id"],
        "importance": row["importance"],
        "status": row["status"],
        "supersedes": row["supersedes"],
        "pin_core": bool(row["pin_core"]),
        "title": row["title"],
        "summary": row["summary"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "evidence_path": row["evidence_path"] or "",
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _format_mem_line(m: dict[str, Any]) -> str:
    ev = f" | 证据:`{m['evidence_path']}`" if m.get("evidence_path") else ""
    return f"- [{m['mem_id']}|{m['kind']}|{m['project_id']}|P{m['importance']}] **{m['title']}**：{m['summary']}{ev}"


def recall(
    *,
    query: str = "",
    project_id: str = "",
    kind: str = "",
    top_k: int = 5,
    budget_tokens: int = 900,
    include_redlines: bool = True,
    include_global_redlines: bool = True,
    paths: StewardPaths | None = None,
) -> dict[str, Any]:
    p = paths or resolve_paths()
    con = _reader(p)
    con.row_factory = sqlite3.Row
    try:
        total_active = con.execute("SELECT COUNT(*) FROM memories WHERE status='active'").fetchone()[0]
        redlines: list[dict[str, Any]] = []
        redline_ids: set[str] = set()
        q_tokens = make_search_tokens(query).split()

        if include_redlines:
            if project_id:
                scope = (project_id, "global") if include_global_redlines else (project_id,)
                placeholders = ",".join("?" for _ in scope)
                rows = con.execute(
                    f"SELECT * FROM memories WHERE status='active' AND kind='redline' AND project_id IN ({placeholders}) "
                    "ORDER BY CASE WHEN project_id=? THEN 0 ELSE 1 END, importance DESC, updated_at DESC",
                    (*scope, project_id),
                ).fetchall()
            elif q_tokens:
                uniq_q = list(dict.fromkeys(q_tokens))[:24]
                fts_q = " OR ".join(f'"{tok}"' for tok in uniq_q)
                rows = con.execute(
                    """
                    SELECT DISTINCT m.* FROM memories m
                    LEFT JOIN memories_fts f ON f.mem_id = m.mem_id AND memories_fts MATCH ?
                    WHERE m.status='active' AND m.kind='redline'
                      AND (f.mem_id IS NOT NULL OR m.project_id='global')
                    ORDER BY CASE WHEN f.mem_id IS NOT NULL THEN 0 ELSE 1 END, m.importance DESC, m.updated_at DESC
                    """,
                    (fts_q,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM memories WHERE status='active' AND kind='redline' ORDER BY importance DESC, updated_at DESC"
                ).fetchall()
            for r in rows:
                d = _row_to_dict(r)
                redlines.append(d)
                redline_ids.add(d["mem_id"])

        candidates: list[dict[str, Any]] = []
        if q_tokens:
            uniq = list(dict.fromkeys(q_tokens))[:24]
            fts_expr = " OR ".join(f'"{tok}"' for tok in uniq)
            sql = """
                SELECT m.*, bm25(memories_fts, 3.0, 1.5, 2.0) AS rank_score
                FROM memories_fts
                JOIN memories m ON m.mem_id = memories_fts.mem_id
                WHERE memories_fts MATCH ? AND m.status = 'active'
            """
            params: list[Any] = [fts_expr]
            if project_id:
                sql += " AND m.project_id IN (?, 'global')"
                params.append(project_id)
            if kind:
                sql += " AND m.kind = ?"
                params.append(kind)
            sql += " ORDER BY rank_score ASC, m.importance DESC, m.updated_at DESC LIMIT ?"
            params.append(max(20, top_k * 4))
            rows = con.execute(sql, params).fetchall()
            for r in rows:
                if r["mem_id"] in redline_ids:
                    continue
                d = _row_to_dict(r)
                proj_bonus = -1.5 if (project_id and d["project_id"] == project_id) else 0.0
                d["_score"] = float(r["rank_score"]) - (d["importance"] * 0.35) + proj_bonus
                candidates.append(d)
            candidates.sort(key=lambda x: x["_score"])
        else:
            sql = "SELECT * FROM memories WHERE status='active'"
            params = []
            if project_id:
                sql += " AND project_id IN (?, 'global')"
                params.append(project_id)
            if kind:
                sql += " AND kind = ?"
                params.append(kind)
            sql += " ORDER BY CASE WHEN project_id=? THEN 0 ELSE 1 END, importance DESC, updated_at DESC LIMIT ?"
            params.extend([project_id or "global", max(20, top_k * 4)])
            rows = con.execute(sql, params).fetchall()
            for r in rows:
                if r["mem_id"] in redline_ids:
                    continue
                candidates.append(_row_to_dict(r))

        used_tokens = 0
        out_redlines: list[dict[str, Any]] = []
        for m in redlines:
            used_tokens += estimate_tokens(_format_mem_line(m))
            out_redlines.append(m)

        out_matches: list[dict[str, Any]] = []
        for m in candidates:
            if len(out_matches) >= top_k:
                break
            cost = estimate_tokens(_format_mem_line(m))
            if out_matches and used_tokens + cost > budget_tokens:
                continue
            if used_tokens + cost > budget_tokens and out_redlines:
                continue
            m.pop("_score", None)
            out_matches.append(m)
            used_tokens += cost

        lines: list[str] = []
        if out_redlines:
            lines.append("【强制命中红线（不占 Top-K 名额）】")
            lines.extend(_format_mem_line(m) for m in out_redlines)
        if out_matches:
            lines.append(f"【按需召回 Top-{len(out_matches)} 长期记忆】")
            lines.extend(_format_mem_line(m) for m in out_matches)
        rendered = "\n".join(lines) if lines else "（无命中长期记忆）"

        return {
            "query": query,
            "project_id": project_id,
            "total_active": total_active,
            "redlines": out_redlines,
            "matches": out_matches,
            "used_tokens": used_tokens,
            "budget_tokens": budget_tokens,
            "budget_exceeded": used_tokens > budget_tokens,
            "estimate_note": "按条目文本估算，中文及中日韩标点每字 1.2，其他字符 0.3 tokens。红线或首条命中可能超预算。",
            "rendered": rendered,
        }
    finally:
        con.close()


def compact_memories(
    *,
    days: int = 30,
    max_importance: int = 2,
    paths: StewardPaths | None = None,
) -> dict[str, int]:
    p = paths or resolve_paths()
    memories = reduce_memories(p)
    cutoff = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))) - dt.timedelta(days=days)
    ts = now_iso()
    archived = 0
    for m in memories:
        if m.get("status") != "active" or m.get("pin_core"):
            continue
        if m.get("kind") in ("redline", "preference", "decision", "lesson"):
            continue
        if int(m.get("importance", 3)) > max_importance:
            continue
        try:
            updated = dt.datetime.fromisoformat(m.get("updated_at", ts))
        except Exception:
            continue
        if updated < cutoff:
            append_event({"mem_id": m["mem_id"], "status": "archived", "updated_at": ts}, p)
            archived += 1
    stats = rebuild_index(p)
    stats["archived_now"] = archived
    return stats


def memory_stats(paths: StewardPaths | None = None) -> dict[str, int]:
    p = paths or resolve_paths()
    memories = reduce_memories(p)
    active = [m for m in memories if m.get("status") == "active"]
    pinned = [m for m in active if m.get("pin_core")]
    core_text = read_core(p)
    return {
        "total": len(memories),
        "active": len(active),
        "redlines": sum(1 for m in active if m.get("kind") == "redline"),
        "pinned_core": len(pinned),
        "core_tokens": estimate_tokens(core_text),
        "core_token_cap": CORE_TOKEN_CAP,
    }
