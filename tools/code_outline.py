"""code_outline: 让模型"先看目录、再精取"，避免整读大文件。

用法:
  python tools/code_outline.py outline <file> [--grep 关键词] [--max 80]
      列出符号目录（类/函数/方法/标题）及行号区间，例: L120-185 def _submit
  python tools/code_outline.py sym <file> <名称> [--max-lines 150]
      只输出该符号的源码（带行号），名称可为 func / Class / Class.method
  python tools/code_outline.py grep <file> <正则> [-C 3] [--max 40]
      带上下文的命中行，并标注命中所在符号

支持: .py（ast 精确区间）；.js/.ts/.jsx/.tsx/.html/.css/.ps1/.sh（正则 + 下一符号推断区间）；.md（标题）。
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

GENERIC = [
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s{2,}(?:async\s+)?(?:static\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{\s*$"),
    re.compile(r"^\s*function\s+([A-Za-z_][\w-]*)\s*[({]", re.I),  # ps1/sh
    re.compile(r"^\s*<(script|style)\b", re.I),
]
KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "else", "function"}


def read_lines(p: Path) -> list[str]:
    return p.read_text(encoding="utf-8", errors="replace").splitlines()


def py_symbols(src: str) -> list[tuple[int, int, str]]:
    out = []

    def walk(nodes, prefix=""):
        for n in nodes:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(n, ast.ClassDef) else "def"
                start = min([n.lineno] + [d.lineno for d in n.decorator_list])
                out.append((start, n.end_lineno or n.lineno, f"{kind} {prefix}{n.name}"))
                if isinstance(n, ast.ClassDef):
                    walk(n.body, f"{prefix}{n.name}.")
    walk(ast.parse(src).body)
    return out


def generic_symbols(lines: list[str], md: bool) -> list[tuple[int, int, str]]:
    found = []
    for i, ln in enumerate(lines, 1):
        if md:
            m = re.match(r"^(#{1,4})\s+(.*)", ln)
            if m:
                found.append((i, f"{m.group(1)} {m.group(2).strip()[:60]}"))
            continue
        for rx in GENERIC:
            m = rx.match(ln)
            if m and m.group(1) not in KEYWORDS:
                found.append((i, m.group(1) if rx is not GENERIC[-1] else f"<{m.group(1)}>"))
                break
    res = []
    for k, (s, name) in enumerate(found):
        e = (found[k + 1][0] - 1) if k + 1 < len(found) else len(lines)
        res.append((s, e, name))
    return res


def symbols(p: Path, lines: list[str]) -> list[tuple[int, int, str]]:
    if p.suffix.lower() == ".py":
        try:
            return py_symbols("\n".join(lines))
        except SyntaxError:
            pass
    return generic_symbols(lines, p.suffix.lower() in {".md", ".markdown"})


def outline_text(p: Path, grep: str | None = None, limit: int = 80) -> str:
    lines = read_lines(p)
    syms = symbols(p, lines)
    if grep:
        rx = re.compile(grep, re.I)
        syms = [s for s in syms if rx.search(s[2])]
    head = f"{p.name}: {len(lines)} 行, {p.stat().st_size // 1024}KB, {len(syms)} 个符号"
    rows = [f"L{s}-{e} ({e - s + 1}行) {n}" for s, e, n in syms[:limit]]
    if len(syms) > limit:
        rows.append(f"... 还有 {len(syms) - limit} 个，用 --grep 过滤")
    return "\n".join([head] + rows)


def cmd_sym(p: Path, name: str, max_lines: int) -> int:
    lines = read_lines(p)
    want = name.lower()
    hits = [s for s in symbols(p, lines)
            if s[2].split(" ", 1)[-1].lower() == want or s[2].split(" ", 1)[-1].lower().endswith("." + want)]
    if not hits:
        print(f"未找到符号 {name}；先运行 outline 查看名称", file=sys.stderr)
        return 1
    for s, e, n in hits[:3]:
        print(f"--- {n}  L{s}-{e}")
        stop = min(e, s + max_lines - 1)
        for i in range(s, stop + 1):
            print(f"{i}: {lines[i - 1]}")
        if stop < e:
            print(f"... 截断，剩余 L{stop + 1}-{e}（read_file 分段读取）")
    return 0


def cmd_grep(p: Path, pattern: str, ctx: int, limit: int) -> int:
    lines = read_lines(p)
    syms = symbols(p, lines)
    rx = re.compile(pattern, re.I)
    hits = [i for i, ln in enumerate(lines, 1) if rx.search(ln)]
    shown = 0
    last = 0
    for i in hits[:limit]:
        owner = next((n for s, e, n in reversed(syms) if s <= i <= e), "-")
        a, b = max(1, i - ctx, last + 1), min(len(lines), i + ctx)
        if a > b:
            continue
        print(f"--- L{i} in {owner}")
        for j in range(a, b + 1):
            print(f"{j}{':' if j == i else ' '} {lines[j - 1][:300]}")
        last = b
        shown += 1
    print(f"[{len(hits)} 处命中，显示 {shown}]")
    return 0


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("outline"); a.add_argument("file"); a.add_argument("--grep"); a.add_argument("--max", type=int, default=80)
    b = sub.add_parser("sym"); b.add_argument("file"); b.add_argument("name"); b.add_argument("--max-lines", type=int, default=150)
    c = sub.add_parser("grep"); c.add_argument("file"); c.add_argument("pattern"); c.add_argument("-C", type=int, default=3); c.add_argument("--max", type=int, default=40)
    ns = ap.parse_args()
    p = Path(ns.file)
    if not p.is_file():
        print(f"文件不存在: {p}", file=sys.stderr)
        return 2
    if ns.cmd == "outline":
        print(outline_text(p, ns.grep, ns.max))
        return 0
    if ns.cmd == "sym":
        return cmd_sym(p, ns.name, ns.max_lines)
    return cmd_grep(p, ns.pattern, ns.C, ns.max)


if __name__ == "__main__":
    sys.exit(main())
