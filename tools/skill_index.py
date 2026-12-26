"""skill_index: Skill 分块索引 —— 先看大纲了解全貌，再按索引细读对应块。

  python tools/skill_index.py toc  <skill>             # 大纲：每块一行（ID / 标题路径 / 大小 / 摘要）
  python tools/skill_index.py find <skill|all> <词...>  # 按关键词找块（标题命中权重高），返回块 ID
  python tools/skill_index.py read <ID> [ID...]         # 细读指定块原文（带真实行号），如 video-recreation#07
  python tools/skill_index.py rebuild                  # 重建全部 Skill 索引
  python tools/skill_index.py build [--all|<skill>]     # 重建索引（toc/find/read 会按 mtime 自动重建）

<skill> 可写技能名（video-recreation）或技能目录路径。分块规则：按 Markdown 标题（# ~ ####）切块，
<600B 的碎块并入前块，>8KB 的块按空行再切。索引缓存在 tools/.skill_index/<skill>.json。
块按标题文本重新定位，文件改动后 ID 若漂移会自动重建，不会读到错位行。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(os.environ.get("AGY_WORKSPACE_ROOT") or Path(__file__).resolve().parent.parent).resolve()
GLOBAL_CONFIG_ROOT = Path(
    os.environ.get("AGY_GLOBAL_CONFIG_ROOT") or (Path.home() / ".gemini" / "config")
).resolve()
SKILL_ROOTS = [ROOT / ".agents" / "skills", GLOBAL_CONFIG_ROOT / "skills"]
CACHE = ROOT / "tools" / ".skill_index"
SOP_ROUTE = GLOBAL_CONFIG_ROOT / "tools" / "sop_route.py"
MIN_CHUNK, MAX_CHUNK = 600, 8000
HEAD = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
ANCHOR_TAG = re.compile(r"<!--\s*anchor:\s*([A-Za-z0-9_.\-]+)\s*-->")
VERSION = 4


def skill_dir(name: str) -> Path:
    p = Path(name)
    if p.is_dir():
        return p.resolve()
    if p.is_file():
        return p.resolve().parent
    for r in SKILL_ROOTS:
        if (r / name).is_dir():
            return r / name
    raise SystemExit(f"未找到技能: {name}（可用: {', '.join(all_skills())}）")


def is_skill_dir(d: Path) -> bool:
    return (d / "SKILL.md").is_file() or (d / "CARD.md").is_file()


def all_skills() -> list[str]:
    out = []
    for r in SKILL_ROOTS:
        if r.is_dir():
            out += sorted(d.name for d in r.iterdir() if is_skill_dir(d))
    return out


def md_files(d: Path) -> list[Path]:
    heads = [d / n for n in ("SKILL.md", "CARD.md") if (d / n).is_file()]
    return heads + sorted(p for p in d.rglob("*.md") if p not in heads and ".skill_index" not in p.parts)


def summarize(lines: list[str]) -> str:
    for ln in lines:
        t = ln.strip().strip("-*>|` ").strip()
        if t and not HEAD.match(ln) and not t.startswith(("---", "```", "<!--")) and not re.fullmatch(r"[:\-| ]+", t):
            t = re.sub(r"\*\*|__|`", "", t)
            return t[:70]
    return ""


def chunk_file(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    marks, stack, in_code = [], [], False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else HEAD.match(ln)
        if m:
            lvl = len(m.group(1))
            stack = [s for s in stack if s[0] < lvl] + [(lvl, m.group(2).strip())]
            marks.append((i, " > ".join(s[1] for s in stack), ln.strip(), len(stack)))
    if not marks or marks[0][0] > 0:
        marks.insert(0, (0, "(开头)", "", 1))
    raw = []
    for k, (s, title, anchor, depth) in enumerate(marks):
        e = marks[k + 1][0] if k + 1 < len(marks) else len(lines)
        raw.append([s, e, title, anchor, depth])
    merged = []
    for c in raw:
        size = sum(len(x.encode("utf-8")) + 1 for x in lines[c[0]:c[1]])
        if merged and size < MIN_CHUNK:
            merged[-1][1] = c[1]
        else:
            merged.append(c)
    out = []
    for s, e, title, anchor, depth in merged:
        parts, cur, cur_size = [], s, 0
        for i in range(s, e):
            cur_size += len(lines[i].encode("utf-8")) + 1
            if cur_size > MAX_CHUNK and not lines[i].strip() and i > cur:
                parts.append((cur, i + 1)); cur, cur_size = i + 1, 0
        parts.append((cur, e))
        for n, (a, b) in enumerate(parts):
            if a >= b:
                continue
            body = lines[a:b]
            anchors = ANCHOR_TAG.findall("\n".join(body))
            out.append({
                "title": title + (f" (续{n})" if n else ""),
                "leaf": title.split(" > ")[-1][:60] + (f" (续{n})" if n else ""),
                "depth": depth,
                "anchor": anchor if n == 0 else body[0].strip(),
                "anchors": anchors,
                "start": a + 1, "end": b,
                "bytes": sum(len(x.encode("utf-8")) + 1 for x in body),
                "summary": summarize(body[1:] if n == 0 else body),
                "text_lc": "\n".join(body).lower(),
            })
    return out


def build(d: Path) -> dict:
    files, chunks = {}, []
    for f in md_files(d):
        rel = f.relative_to(d).as_posix()
        files[rel] = f.stat().st_mtime
        for c in chunk_file(f):
            c["file"] = rel
            chunks.append(c)
    for i, c in enumerate(chunks, 1):
        c["id"] = f"{d.name}#{i:02d}"
    idx = {"version": VERSION, "skill": d.name, "dir": str(d), "files": files, "chunks": chunks}
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        (CACHE / f"{d.name}.json").write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    except OSError:
        # 只读缓存目录或只读旧缓存文件时，安全退回内存刚构建的索引，不阻断只读查询
        pass
    return idx


def load(d: Path) -> dict:
    f = CACHE / f"{d.name}.json"
    try:
        idx = json.loads(f.read_text(encoding="utf-8"))
        cur = {p.relative_to(d).as_posix(): p.stat().st_mtime for p in md_files(d)}
        if idx.get("version") == VERSION and idx.get("dir") == str(d) and idx.get("files") == cur:
            return idx
    except Exception:
        pass
    return build(d)


def toc_text(d: Path, limit: int = 200, only: set[str] | None = None) -> str:
    idx = load(d)
    chunks = [c for c in idx["chunks"] if only is None or c["file"] in only]
    total = sum(c["bytes"] for c in chunks)
    out = [f"[{idx['skill']}] {len(chunks)} 块 / {total // 1024}KB。左列为块号，细读: `python tools/skill_index.py read {idx['skill']}#<块号> [...]`"]
    last = None
    for c in chunks[:limit]:
        if c["file"] != last:
            out.append(f"== {c['file']}")
            last = c["file"]
        s = f" — {c['summary'][:40]}" if c["summary"] and c["depth"] <= 2 else ""
        out.append(f"{c['id'].split('#')[1]} {'  ' * (c['depth'] - 1)}{c['leaf']} ({c['bytes'] / 1024:.1f}K){s}")
    if len(chunks) > limit:
        out.append(f"... 共 {len(chunks)} 块，用 find 过滤")
    return "\n".join(out)


def owner_of(f: Path) -> Path | None:
    f = f.resolve()
    for r in SKILL_ROOTS:
        try:
            rel = f.relative_to(r.resolve())
        except ValueError:
            continue
        if len(rel.parts) >= 2 and is_skill_dir(r / rel.parts[0]):
            return r / rel.parts[0]
    return None


def cmd_route(query: str) -> int:
    """第一层 sop_route（业务线 index.yaml 任务→必读卡）+ 第二层块级大纲，一步给出全貌。"""
    import importlib.util

    route_script = SOP_ROUTE
    if not route_script.is_file():
        fallback = Path.home() / ".gemini" / "config" / "tools" / "sop_route.py"
        if fallback.is_file():
            route_script = fallback
    if not route_script.is_file():
        print(f"sop_route 不可用: 未找到 {SOP_ROUTE}", file=sys.stderr)
        return 2
    try:
        spec = importlib.util.spec_from_file_location("_agy_sop_route", route_script)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载模块 spec: {route_script}")
        sop_route = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sop_route)
    except Exception as e:
        print(f"sop_route 不可用: {e}", file=sys.stderr)
        return 2
    hit = sop_route.resolve(query, [str(ROOT)])
    if hit.get("status") != "ok":
        print(json.dumps(hit, ensure_ascii=False, indent=1)[:3000])
        print("未唯一命中任务；改用 task_id 或 `toc <skill>`。")
        return 1
    files = [Path(str(x.get("path", x)) if isinstance(x, dict) else str(x))
             for k in ("cards", "files", "required", "linked") for x in (hit.get(k) or [])]
    print(f"任务 {hit.get('task_id') or hit.get('id', '')}：{hit.get('title', '')}")
    groups: dict[Path, set[str]] = {}
    for f in files:
        d = owner_of(f)
        if d:
            groups.setdefault(d, set()).add(f.resolve().relative_to(d.resolve()).as_posix())
        else:
            print(f"(非 Skill 文件) {f}")
    for d, rels in groups.items():
        print(toc_text(d, only=rels))
    if hit.get("runners"):
        print(f"调用外部 Skill（另行 toc）：{', '.join(hit['runners'])}")
    if hit.get("next"):
        print(f"本步完成后：skill_index.py route {hit['next']}")
    return 0


def cmd_find(target: str, words: list[str], limit: int) -> None:
    dirs = [skill_dir(s) for s in all_skills()] if target == "all" else [skill_dir(target)]
    ws = [w.lower() for w in words]
    hits = []
    for d in dirs:
        for c in load(d)["chunks"]:
            t = c["title"].lower()
            score = sum(5 * t.count(w) + c["text_lc"].count(w) for w in ws)
            if score and all(w in t or w in c["text_lc"] for w in ws):
                hits.append((score, c))
    hits.sort(key=lambda x: -x[0])
    for score, c in hits[:limit]:
        print(f"{c['id']} [{score}] {c['file']} :: {c['title']} ({c['bytes'] / 1024:.1f}KB)")
    print(f"[{len(hits)} 块命中，显示 {min(len(hits), limit)}] 细读: python tools/skill_index.py read <ID>")


def locate(d: Path, c: dict) -> tuple[list[str], int, int]:
    lines = (d / c["file"]).read_text(encoding="utf-8", errors="replace").splitlines()
    s = c["start"] - 1
    if c["anchor"] and (s >= len(lines) or lines[s].strip() != c["anchor"]):
        found = [i for i, ln in enumerate(lines) if ln.strip() == c["anchor"]]
        if not found:
            raise LookupError
        shift = found[0] - s
        return lines, found[0], min(len(lines), c["end"] + shift)
    return lines, s, min(len(lines), c["end"])


def resolve_chunks(chunks: list[dict], cid: str) -> list[dict]:
    """按块号（skill#01）或语义锚点（skill#anchor）解析匹配的 1..N 个块（保序去重）。"""
    _, _, token = cid.partition("#")
    exact = [x for x in chunks if x.get("id") == cid]
    if exact:
        return exact
    if not token:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for x in chunks:
        if token in (x.get("anchors") or []):
            xid = str(x.get("id") or "")
            if xid not in seen:
                seen.add(xid)
                out.append(x)
    return out


def cmd_read(ids: list[str], max_bytes: int) -> int:
    used, rc = 0, 0
    for cid in ids:
        name, _, _ = cid.partition("#")
        d = skill_dir(name)
        idx = load(d)
        matched = resolve_chunks(idx["chunks"], cid)
        if not matched:
            print(f"!! 无此块 {cid}，先 toc 查看", file=sys.stderr); rc = 1; continue
        rebuilt = False
        for c in matched:
            try:
                lines, a, b = locate(d, c)
            except LookupError:
                if not rebuilt:
                    idx = build(d)
                    rebuilt = True
                    refreshed = resolve_chunks(idx["chunks"], cid)
                    if not refreshed:
                        print(f"!! {cid} 已失效，索引已重建，请重新 toc", file=sys.stderr); rc = 1; break
                    matched = refreshed
                target = next((x for x in matched if x.get("id") == c.get("id")), matched[0])
                lines, a, b = locate(d, target)
                c = target
            print(f"--- {cid} | {c['file']} L{a + 1}-{b} | {c['title']}")
            for i in range(a, b):
                used += len(lines[i].encode("utf-8")) + 1
                if used > max_bytes:
                    print(f"... 达到 {max_bytes // 1024}KB 单次上限，剩余请分次 read"); return rc
                print(f"{i + 1}: {lines[i]}")
    return rc


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", aliases=["rebuild"]); b.add_argument("skill", nargs="?"); b.add_argument("--all", action="store_true")
    t = sub.add_parser("toc"); t.add_argument("skill")
    ro = sub.add_parser("route"); ro.add_argument("query")
    f = sub.add_parser("find"); f.add_argument("skill"); f.add_argument("words", nargs="+"); f.add_argument("--max", type=int, default=12)
    r = sub.add_parser("read"); r.add_argument("ids", nargs="+"); r.add_argument("--max-bytes", type=int, default=24000)
    ns = ap.parse_args()
    if ns.cmd in {"build", "rebuild"}:
        names = all_skills() if ns.all or not ns.skill else [ns.skill]
        for n in names:
            idx = build(skill_dir(n))
            print(f"{idx['skill']}: {len(idx['chunks'])} 块")
        return 0
    if ns.cmd == "toc":
        print(toc_text(skill_dir(ns.skill)))
        return 0
    if ns.cmd == "route":
        return cmd_route(ns.query)
    if ns.cmd == "find":
        cmd_find(ns.skill, ns.words, ns.max)
        return 0
    return cmd_read(ns.ids, ns.max_bytes)


if __name__ == "__main__":
    sys.exit(main())
